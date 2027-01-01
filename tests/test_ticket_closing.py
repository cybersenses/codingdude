# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""R111: a ticket closes on the evaluator's PASS or on the user's word."""

from __future__ import annotations

import os
import subprocess

import pytest
from helpers import scripted
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from codingdude.approvals import ApprovalPolicy
from codingdude.execution import (
    EVALUATOR_CAP,
    ExecutionStore,
    build_execution_toolset,
    content_tree,
)
from codingdude.roadmap import RoadmapStore, build_roadmap_toolset


def git(root, *args):
    subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t', *args],
                   cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '-q')
    (root / 'a.py').write_text('A = 1\n')
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', 'start')
    return root


class Says:
    """An evaluator that gives these verdicts in turn, and keeps the last."""

    def __init__(self, store, *verdicts):
        self.store, self.verdicts, self.passes = store, list(verdicts), 0

    async def evaluate(self, ticket_id, attempt_id, trigger, step_index=None):
        self.passes += 1
        verdict = self.verdicts.pop(0) if len(self.verdicts) > 1 else self.verdicts[0]
        if isinstance(verdict, Exception):
            raise verdict
        record = {'trigger': trigger, 'verdict': verdict, 'summary': f'said {verdict}',
                  'findings': [] if verdict == 'PASS' else [
                      {'file': 'a.py', 'symbol': 'A', 'note': 'still 1'}],
                  'tree': content_tree(self.store.workdir)}
        self.store.record_evaluation(attempt_id, record)
        return record


class Ticket:
    def __init__(self, db, repo, *verdicts, answer=None, **policy):
        self.board = RoadmapStore(db)
        self.wd = str(repo)
        self.id = self.board.create_ticket(self.wd, 'set A', 'A must be 2')
        self.store = ExecutionStore(db, self.wd)
        self.evaluator = Says(self.store, *verdicts)
        self.asked: list[str] = []
        self.policy = ApprovalPolicy(**policy)
        if answer:
            async def ask(command):
                self.asked.append(command)
                return answer
            self.policy.ask = ask
        self.tools = build_execution_toolset(
            self.store, 's1', evaluator=self.evaluator, approvals=self.policy).tools
        self.planning = build_roadmap_toolset(
            self.board, self.wd, approvals=self.policy).tools

    async def work(self, *steps):
        await self.tools['claim_ticket'].function(self.id, list(steps or ['step']))
        for i in range(len(steps or ['step'])):
            await self.tools['update_execution_step'].function(
                i, 'done', command='pytest', exit_code=0, key_output_line='1 passed')
        return self

    async def release(self):
        return await self.tools['release_ticket'].function('done')

    @property
    def status(self):
        return next(t['status'] for t in self.board.list_tickets(self.wd)
                    if t['id'] == self.id)

    @property
    def verdicts(self):
        return [e['verdict'] for e in
                self.store.evaluations(self.store.resume_state(self.id)['id'])]


async def test_a_pass_closes_the_ticket(db, repo):
    ticket = await Ticket(db, repo, 'PASS').work()
    assert 'PASS' in await ticket.release()
    assert ticket.status == 'done' and ticket.evaluator.passes == 1


async def test_needs_work_goes_back_to_the_agent_with_its_findings(db, repo):
    ticket = await Ticket(db, repo, 'NEEDS_WORK', 'PASS', answer='approve').work()
    said = await ticket.release()
    assert 'stays open' in said and 'a.py A: still 1' in said
    assert ticket.status == 'in_progress' and ticket.asked == []
    await ticket.release()
    assert ticket.status == 'done'


@pytest.mark.parametrize('answer, status', [('approve', 'done'), ('deny', 'in_progress')])
@pytest.mark.parametrize('verdict', ['NO_VERDICT', RuntimeError('model gone')])
async def test_without_a_verdict_the_user_decides(db, repo, verdict, answer, status):
    ticket = await Ticket(db, repo, verdict, answer=answer).work()
    said = await ticket.release()
    assert len(ticket.asked) == 1 and 'WITHOUT A PASS' in ticket.asked[0]
    assert ticket.status == status
    assert ('OVERRIDDEN' in ticket.verdicts) == (answer == 'approve')
    assert ('stays open' in said) == (answer == 'deny')


async def test_a_spent_cap_goes_to_the_user_too(db, repo):
    ticket = await Ticket(db, repo, 'NEEDS_WORK', answer='deny').work()
    for _ in range(EVALUATOR_CAP):
        await ticket.release()
    assert ticket.asked == []
    assert 'NEEDS_OPERATOR' in await ticket.release()
    assert len(ticket.asked) == 1 and ticket.evaluator.passes == EVALUATOR_CAP


@pytest.mark.parametrize('policy', [{'yolo': True}, {'mode': 'unattended'}])
async def test_no_switch_answers_for_the_user(db, repo, policy):
    ticket = await Ticket(db, repo, 'NO_VERDICT', **policy).work()
    assert 'stays open' in await ticket.release()
    assert ticket.status == 'in_progress'


async def test_an_unattended_run_never_waits_for_a_card(db, repo):
    ticket = await Ticket(db, repo, 'NO_VERDICT', answer='approve',
                          mode='unattended').work()
    assert 'stays open' in await ticket.release()
    assert ticket.asked == []


async def test_a_milestones_pass_is_not_the_tickets(db, repo):
    ticket = await Ticket(db, repo, 'PASS', 'NEEDS_WORK').work('[milestone] one', 'two')
    assert 'stays open' in await ticket.release()


async def test_a_pass_is_for_the_files_it_graded_committed_or_not(db, repo):
    ticket = await Ticket(db, repo, 'PASS').work()
    await ticket.tools['evaluate_work'].function(ticket.id)
    (repo / 'a.py').write_text('A = 2\n')
    tree = content_tree(str(repo))
    assert 'changed after' in ticket.store.close_objection(ticket.id, tree)
    await ticket.tools['evaluate_work'].function(ticket.id)
    git(repo, 'commit', '-qam', 'the work')
    assert content_tree(str(repo)) == tree
    await ticket.release()
    assert ticket.evaluator.passes == 2 and ticket.status == 'done'


def test_content_tree_sees_a_same_second_same_size_edit(repo):
    """A same-size edit whose mtime matches the cached stat is still seen.

    The index copy must keep the real index's mtime: git only re-hashes a
    racy entry (entry mtime >= index file mtime), so a copy stamped with the
    current time trusts the stale stat cache and misses the edit.
    """
    t0 = os.stat(repo).st_mtime - 100           # a whole second in the past
    index = repo / '.git' / 'index'
    # re-record a.py's stat at t0: utime the file, re-add it, then set the
    # index file's own mtime to the same second (the racy condition)
    os.utime(repo / 'a.py', (t0, t0))
    git(repo, 'add', '-A')
    git(repo, 'update-index', '--refresh')
    os.utime(index, (t0, t0))

    before = content_tree(str(repo))
    (repo / 'a.py').write_text('B = 2\n')       # same size as 'A = 1\n'
    os.utime(repo / 'a.py', (t0, t0))           # stat still matches the entry
    assert content_tree(str(repo)) != before    # the edit must be seen


def test_reading_the_tree_leaves_the_index_alone(repo):
    (repo / 'new.py').write_text('N = 1\n')
    before = subprocess.run(['git', 'status', '--porcelain'], cwd=repo,
                            capture_output=True).stdout
    assert content_tree(str(repo))
    assert subprocess.run(['git', 'status', '--porcelain'], cwd=repo,
                          capture_output=True).stdout == before == b'?? new.py\n'
    assert content_tree(str(repo.parent)) is None


@pytest.mark.parametrize('answer, status', [(None, 'todo'), ('deny', 'todo'), ('approve', 'done')])
async def test_the_board_tool_is_no_way_around_it(db, repo, answer, status):
    ticket = Ticket(db, repo, 'NEEDS_WORK', answer=answer, yolo=True)
    said = await ticket.planning['update_ticket'].function(ticket.id, 'done')
    assert ticket.status == status
    assert ('stays open' in said) == (status == 'todo')


async def test_the_board_tool_closes_what_the_evaluator_passed(db, repo):
    ticket = await Ticket(db, repo, 'PASS').work()
    await ticket.tools['evaluate_work'].function(ticket.id)
    await ticket.planning['update_ticket'].function(ticket.id, 'done')
    assert ticket.status == 'done'


# --- the Planning panel ------------------------------------------------------


async def test_the_panel_says_why_and_closes_when_the_user_insists(
        tmp_path, repo, monkeypatch):
    from fastapi.testclient import TestClient

    from codingdude.db import Database
    from codingdude.server import create_app

    home = tmp_path / 'home'
    monkeypatch.setenv('CODEDUDE_HOME', str(home))
    app = create_app(home=home, token='test-token', allow_testclient=True)
    app.state.port = 8000
    ticket = await Ticket(Database.connect(home), repo, 'NEEDS_WORK').work()
    await ticket.release()
    with TestClient(app) as client:
        def close(**more):
            return client.put(
                f'/planning/tickets/{ticket.id}', params={'workdir': str(repo)},
                json={'status': 'done', **more},
                headers={'Authorization': f'Bearer {app.state.token}'})

        refused = close()
        assert refused.status_code == 409
        assert refused.json()['detail'] == 'NEEDS_WORK - said NEEDS_WORK'
        assert ticket.status == 'in_progress'
        assert close(override=True).status_code == 200
    assert ticket.status == 'done' and ticket.verdicts[-1] == 'OVERRIDDEN'


# --- the grading run itself --------------------------------------------------


async def graded(db, repo, reply, **kw):
    from types import SimpleNamespace

    from codingdude.evaluator import WorkEvaluator

    ticket = Ticket(db, repo, 'PASS')
    ticket.store.claim(ticket.id, 's1', plan_steps=['step'])
    (repo / 'a.py').write_text('A = 2\n')
    git(repo, 'commit', '-qam', 'the work')
    session = db.create_session(repo)
    record = await WorkEvaluator(
        db, repo, scripted(reply), db_session=session,
        delegation_config=SimpleNamespace(max_requests=3),
    ).evaluate(ticket.id, ticket.store.resume_state(ticket.id)['id'], 'release')
    return record, db.session_usage(session)


def call(name, **args):
    return ModelResponse(parts=[ToolCallPart(name, args)])


async def test_work_that_is_already_committed_is_still_there_to_grade(db, repo):
    seen = []

    def reply(messages, info):
        seen.append(str(messages[0].parts))
        if len(seen) > 1:
            return ModelResponse(parts=[TextPart('ok')])
        return call('submit_verdict', verdict='PASS', findings=[], summary='fine')

    record, _ = await graded(db, repo, reply)
    assert '+A = 2' in seen[0]
    assert record['verdict'] == 'PASS' and record['tree'] == content_tree(str(repo))


async def test_a_grader_that_reads_too_long_is_asked_for_its_verdict(db, repo):
    offered = []

    def reply(messages, info):
        tools = {t.name for t in info.function_tools}
        offered.append(tools)
        if 'read_file' in tools:
            return call('read_file', path='a.py')
        if any(getattr(p, 'tool_name', '') == 'submit_verdict'
               for m in messages for p in m.parts):
            return ModelResponse(parts=[TextPart('ok')])
        return call('submit_verdict', verdict='PASS', findings=[], summary='read it')

    record, spent = await graded(db, repo, reply)
    assert (record['verdict'], record['summary']) == ('PASS', 'read it')
    assert len(offered) == 5 and spent['requests'] == 5
