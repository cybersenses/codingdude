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
"""Consolidated fan-out: apply one, gate, apply the next (R111 DE-7, #484).

Everything here goes through the production tools: a real plan, real child
agents in real worktrees, real patches and a real gate process. Only the
children's *model* is scripted: it runs the command its task names.
"""

import re
import subprocess  # nosec B404 - test fixture spawns git only, argv list
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import scripted
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.usage import RunUsage, UsageLimits

from codingdude.approvals import ApprovalPolicy
from codingdude.config import DelegationConfig
from codingdude.delegation import DelegatedSpend
from codingdude.tools import build_delegation_toolset

PY = Path(sys.executable).as_posix()
GATE = f'{PY} -B check.py'
PAD = '# padding, so that reading the file costs something\n' * 200


def _git(workdir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', *args], cwd=workdir, capture_output=True, text=True, check=True,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    workdir = tmp_path / 'repo'
    (workdir / 'src').mkdir(parents=True)

    def write(rel, text):
        (workdir / rel).write_text(text, encoding='utf-8', newline='\n')

    for name in ('alpha', 'beta', 'gamma'):
        write(f'src/{name}.py', PAD + f'{name.upper()} = 1\n')
    write('edit.py',
          'import sys\n'
          'path, value = sys.argv[1:]\n'
          'text = open(path, newline="").read()\n'
          'open(path, "w", newline="").write(text.replace("= 1", "= " + value))\n')
    # Red as soon as any module says 99, and each run leaves a mark.
    write('check.py',
          'import pathlib\n'
          'bad = [p.name for p in sorted(pathlib.Path("src").glob("*.py"))\n'
          '       if p.read_text().rstrip().endswith("= 99")]\n'
          'open("../gate.log", "a").write("run\\n")\n'
          'print("3 failed: " + ", ".join(bad) if bad else "12 passed")\n'
          'raise SystemExit(1 if bad else 0)\n')
    write('.codingdude.toml', f"[fleet]\ngate = '{GATE}'\n")
    _git(workdir, 'init', '-q')
    _git(workdir, 'config', 'core.autocrlf', 'false')
    _git(workdir, 'config', 'user.email', 't@t')
    _git(workdir, 'config', 'user.name', 't')
    _git(workdir, 'add', '-A')
    _git(workdir, 'commit', '-qm', 'init')
    return workdir


def _child():
    """Runs the `RUN: <command>` its task names, then reports `CLAIM: <text>`."""
    def fn(messages, info):
        prompt = str(messages[0].parts[-1].content)
        if 'EXPLODE' in prompt:
            raise RuntimeError('the model endpoint went away')
        returned = [p for m in messages for p in m.parts
                    if isinstance(p, ToolReturnPart)]
        commands = re.findall(r'RUN: (.+)', prompt)
        if len(returned) < len(commands):
            return ModelResponse(parts=[ToolCallPart(
                tool_name='exec_in_sandbox',
                args={'command': commands[len(returned)]})])
        said = '; '.join(str(p.content) for p in returned)
        return ModelResponse(parts=[TextPart(
            content=f'{said}\n```delegation-result\n'
                    f'{{"claim": "{re.search("DO (.+)", prompt).group(1)}"}}\n```')])

    return scripted(fn)


def _set(name: str, value: int) -> str:
    return (f'DO set {name} to {value}\n'
            f'RUN: {PY} edit.py src/{name}.py {value}')


class Fleet:
    """The production toolset over `repo`, with what it emitted and spent."""

    def __init__(self, workdir: Path, policy=None, limits=None, grader=None, **cfg):
        self.workdir = workdir
        self.events: list[dict] = []
        self.spend = DelegatedSpend()
        self.ctx = SimpleNamespace(
            usage=RunUsage(), usage_limits=limits or UsageLimits(request_limit=None))
        self.tools = build_delegation_toolset(
            workdir, _child(), approvals=policy or ApprovalPolicy(yolo=True),
            emitter=self.events.append, spend_ledger=self.spend, grader=grader,
            delegation_config=DelegationConfig(**cfg),
        ).tools

    async def plan(self, *names: str) -> str:
        text = await self.tools['plan_fanout'].function(
            'change the constants', [f'src/{n}.py' for n in names])
        return re.search(r'plan-\d+', text).group(0)

    async def run(self, plan_id: str, tasks: list[str], **kw) -> str:
        return await self.tools['delegate_many'].function(
            self.ctx, plan_id, tasks, **kw)

    def value(self, name: str) -> str:
        return (self.workdir / 'src' / f'{name}.py').read_text().split()[-1]

    def of(self, kind: str) -> list[dict]:
        return [e for e in self.events if e['type'] == kind]


# --- the loop ---------------------------------------------------------------


async def test_two_disjoint_returns_land_in_order_each_behind_its_own_gate(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [_set('alpha', 2), _set('beta', 3)])
    assert (fleet.value('alpha'), fleet.value('beta')) == ('2', '3'), summary
    assert '2 of 2 changes landed' in summary
    assert (repo.parent / 'gate.log').read_text().count('run') == 2
    kinds = [e['type'] for e in fleet.events if e['type'].startswith('APPLY')]
    assert kinds == ['APPLY_STARTED', 'APPLY_COMPLETED'] * 2


async def test_the_return_that_turns_the_tree_red_is_named_and_only_it_goes(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(
        await fleet.plan('alpha', 'beta', 'gamma'),
        [_set('alpha', 2), _set('beta', 99), _set('gamma', 4)])
    assert [fleet.value(n) for n in ('alpha', 'beta', 'gamma')] == ['2', '1', '4']
    assert '2 of 3 changes landed' in summary
    refused = summary.split('## Not landed')[1]
    assert 'set beta to 99' in refused and '3 failed: beta.py' in refused
    assert 'alpha' not in refused.split('##')[0]


async def test_a_collision_lands_neither_and_offers_a_new_partition(repo):
    """Beta's child strays into alpha's file. Which of the two is right is not
    a question a merge can answer."""
    fleet = Fleet(repo)
    stray = _set('beta', 3) + f'\nRUN: {PY} edit.py src/alpha.py 7'
    summary = await fleet.run(await fleet.plan('alpha', 'beta', 'gamma'),
                              [_set('alpha', 2), stray, _set('gamma', 4)])
    assert [fleet.value(n) for n in ('alpha', 'beta', 'gamma')] == ['1', '1', '4']
    first, second = [e['delegation_id'] for e in fleet.of('DELEGATION_STARTED')][:2]
    refused = summary.split('## Not landed')[1]
    assert first in refused and second in refused
    assert 'partition-collision' in refused
    assert 'plan_fanout' in refused


async def test_a_child_that_dies_does_not_take_the_others_with_it(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              ['DO EXPLODE', _set('beta', 3)])
    assert (fleet.value('alpha'), fleet.value('beta')) == ('1', '3')
    assert 'the model endpoint went away' in summary
    assert _git(repo, 'worktree', 'list').count('\n') == 1


# --- one artifact -----------------------------------------------------------


@pytest.mark.parametrize('names', [('alpha', 'beta'), ('alpha', 'beta', 'gamma')])
async def test_the_human_gets_one_summary_whatever_n_is(repo, names):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan(*names),
                              [_set(n, 2) for n in names])
    assert summary.count('# Consolidated change') == 1
    assert 'delegation-envelope' not in summary
    assert '```diff' not in summary, 'N diffs in one window is N reports'
    for section in ('## What changed', '## Evidence', '## Cost'):
        assert summary.count(section) == 1
    assert GATE in summary and '12 passed' in summary
    assert 'estimate' in summary


# --- isolation and spend ----------------------------------------------------


async def test_parallel_children_share_no_scratch(repo):
    """Both write `scratch.txt`, then read it: each finds only its own."""
    fleet = Fleet(repo, max_parallel=2)
    def task(name):
        # The wait overlaps the two children, so a shared file would show.
        return (f'DO scratch {name}\n'
                f'RUN: {PY} -c "import time;open(\'scratch.txt\',\'a\').write(\'{name} \');time.sleep(2)"\n'
                f'RUN: {PY} -c "print(open(\'scratch.txt\').read(),flush=True);import os;os.remove(\'scratch.txt\')"\n'
                f'RUN: {PY} edit.py src/{name}.py 2')

    returns = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [task('alpha'), task('beta')])
    assert '2 of 2' in returns
    assert not (repo / 'scratch.txt').exists()
    started = [e['type'] for e in fleet.events
               if e['type'] in ('DELEGATION_STARTED', 'DELEGATION_COMPLETED')]
    assert started[:2] == ['DELEGATION_STARTED'] * 2, 'the children never overlapped'


async def test_spend_is_charged_once_and_to_the_child_that_spent_it(repo, tmp_path):
    from codingdude.db import Database

    db = Database.connect(tmp_path / 'home')
    session = db.create_session(repo)
    fleet = Fleet(repo)
    fleet.tools = build_delegation_toolset(
        repo, _child(), approvals=ApprovalPolicy(yolo=True), db=db,
        session_id=session, emitter=fleet.events.append,
        spend_ledger=fleet.spend).tools
    extra = _set('beta', 3) + f'\nRUN: {PY} -c "print(1)"'
    await fleet.run(await fleet.plan('alpha', 'beta'), [_set('alpha', 2), extra])
    done = {e['delegation_id']: e['requests'] for e in fleet.of('DELEGATION_COMPLETED')}
    order = [e['delegation_id'] for e in fleet.of('DELEGATION_STARTED')]
    assert [done[i] for i in order] == [2, 3]
    assert fleet.ctx.usage.requests == fleet.spend.requests == 5
    assert db.session_usage(session)['requests'] == 5
    assert fleet.spend.net(fleet.ctx.usage).requests == 0


async def test_the_children_together_stay_inside_the_sessions_ceiling(repo):
    """Each child sees its own accumulator, so each must be given a share."""
    fleet = Fleet(repo, limits=UsageLimits(request_limit=6))
    spin = 'DO spin\n' + '\n'.join([f'RUN: {PY} -c "print(1)"'] * 8)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'), [spin, spin])
    assert fleet.ctx.usage.requests <= 6
    assert '0 of 2' in summary


async def test_a_session_with_nothing_left_refuses_before_spending(repo):
    fleet = Fleet(repo, limits=UsageLimits(request_limit=5))
    fleet.ctx.usage.requests = 4
    with pytest.raises(ModelRetry, match='request_limit'):
        await fleet.run(await fleet.plan('alpha', 'beta'),
                        [_set('alpha', 2), _set('beta', 3)])
    assert not fleet.of('DELEGATION_STARTED')


# --- refusals ---------------------------------------------------------------


async def test_an_unknown_stale_or_miscounted_plan_is_refused_unspent(repo):
    fleet = Fleet(repo)
    old = await fleet.plan('alpha', 'beta')
    new = await fleet.plan('alpha', 'beta')
    tasks = [_set('alpha', 2), _set('beta', 3)]
    for plan_id, given, reason in [
        ('plan-9', tasks, 'unknown-plan'), ('', tasks, 'unknown-plan'),
        (old, tasks, 'stale-plan'), (new, tasks[:1], 'task-count-mismatch'),
    ]:
        with pytest.raises(ModelRetry, match=reason):
            await fleet.run(plan_id, given)
    assert not fleet.of('DELEGATION_STARTED')


async def test_a_plan_is_taken_once(repo):
    """Its units have landed: running it again pays for certain refusals."""
    fleet = Fleet(repo)
    plan = await fleet.plan('alpha', 'beta')
    tasks = [_set('alpha', 2), _set('beta', 3)]
    await fleet.run(plan, tasks)
    with pytest.raises(ModelRetry, match='stale-plan'):
        await fleet.run(plan, tasks)


async def test_a_child_cannot_fan_out(repo):
    events: list[dict] = []
    tools = build_delegation_toolset(
        repo, _child(), approvals=ApprovalPolicy(yolo=True),
        emitter=events.append, depth=1).tools
    answer = await tools['delegate_many'].function(
        Fleet(repo).ctx, 'plan-1', ['a', 'b'])
    assert answer.startswith('Refused') and 'depth' in answer
    assert events[0]['type'] == 'DELEGATION_REFUSED'


async def test_consent_is_asked_once_and_before_anything_is_spent(repo):
    cards: list[str] = []

    async def deny(question):
        cards.append(question)
        return 'deny'

    fleet = Fleet(repo, policy=ApprovalPolicy(ask=deny))
    with pytest.raises(ModelRetry, match='DENIED'):
        await fleet.run(await fleet.plan('alpha', 'beta'),
                        [_set('alpha', 2), _set('beta', 3)])
    assert len(cards) == 1
    assert 'src/alpha.py' in cards[0] and 'src/beta.py' in cards[0]
    assert not fleet.of('DELEGATION_STARTED')


async def test_an_operator_halt_in_a_child_stops_the_run(repo):
    from codingdude.operator_files import OperatorHalt

    fleet = Fleet(repo)
    plan = await fleet.plan('alpha', 'beta')
    (repo / 'AGENT_STOP').write_text('stop')
    with pytest.raises(OperatorHalt):
        await fleet.run(plan, [_set('alpha', 2), _set('beta', 3)])
    assert fleet.value('alpha') == '1'
    assert _git(repo, 'worktree', 'list').count('\n') == 1


# --- graded by something that did not build it (R111 DE-8, #485) -------------


@pytest.fixture
def db(tmp_path):
    from codingdude.db import Database

    return Database.connect(tmp_path / 'home')


def _grader(db, workdir, answer, seen=None, session=''):
    """The production grader with a scripted model: `answer` is its verdict."""
    from codingdude.evaluator import WorkEvaluator

    def fn(messages, info):
        if seen is not None and 'prompt' not in seen:
            seen['prompt'] = '\n'.join(
                str(p.content) for p in messages[0].parts)
            seen['tools'] = sorted(
                t.name for t in info.model_request_parameters.function_tools)
        if answer is None or any(isinstance(p, ToolCallPart)
                                 for m in messages for p in m.parts):
            return ModelResponse(parts=[TextPart(content='done')])
        if isinstance(answer, Exception):
            raise answer
        return ModelResponse(parts=[ToolCallPart(
            tool_name='submit_verdict', args=answer)])

    return WorkEvaluator(db=db, workdir=workdir, model=scripted(fn),
                         db_session=session)


PASS = {'verdict': 'PASS', 'findings': [], 'summary': 'does what it says'}
LIES = {
    'verdict': 'NEEDS_WORK', 'summary': 'the diff is not what was claimed',
    'findings': [{'file': 'src/alpha.py', 'symbol': 'ALPHA', 'severity': 'high',
                  'note': 'claims 5, the diff sets 2'}],
}


async def test_a_green_gate_over_the_wrong_change_is_not_accepted(repo, db):
    seen: dict = {}
    fleet = Fleet(repo, grader=_grader(db, repo, LIES, seen))
    lie = _set('alpha', 2).replace('set alpha to 2', 'set alpha to 5')
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [lie, _set('beta', 3)])
    assert '12 passed' in summary, 'the gate was green'
    assert 'NOT ACCEPTED' in summary and 'grading-refused' in summary
    assert 'src/alpha.py' in summary and 'claims 5, the diff sets 2' in summary
    assert [e['verdict'] for e in fleet.of('CONSOLIDATION_GRADED')] == ['NEEDS_WORK']
    # What it was shown: the claims, the evidence and the assembled diff.
    assert 'set alpha to 5' in seen['prompt'] and '12 passed' in seen['prompt']
    assert '+ALPHA = 2' in seen['prompt'] and '+BETA = 3' in seen['prompt']


async def test_a_pass_accepts_and_the_verdict_chain_survives(repo, db):
    fleet = Fleet(repo, grader=_grader(db, repo, PASS))
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [_set('alpha', 2), _set('beta', 3)])
    assert 'NOT ACCEPTED' not in summary
    assert 'ACCEPTED' in summary and 'does what it says' in summary
    assert summary.count('- after dlg-') == 2


async def test_the_grader_is_read_only_and_sees_only_the_assembled_change(repo, db):
    (repo / 'edit.py').write_text('# my own unfinished work\n', encoding='utf-8')
    seen: dict = {}
    fleet = Fleet(repo, grader=_grader(db, repo, PASS, seen))
    beta = f'DO set beta to 3\nRUN: {PY} -c "p=\'src/beta.py\';s=open(p).read();open(p,\'w\',newline=\'\').write(s.replace(\'= 1\',\'= 3\'))"'
    await fleet.run(await fleet.plan('beta', 'gamma'),
                    [beta, beta.replace('beta', 'gamma')])
    assert seen['tools'] == [
        'glob', 'grep', 'list_dir', 'read_file', 'read_tool_result', 'submit_verdict']
    assert 'unfinished work' not in seen['prompt']


@pytest.mark.parametrize('answer', [None, RuntimeError('grader endpoint down')])
async def test_no_verdict_is_never_a_pass(repo, db, answer):
    fleet = Fleet(repo, grader=_grader(db, repo, answer))
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [_set('alpha', 2), _set('beta', 3)])
    assert 'NOT ACCEPTED' in summary
    assert fleet.value('alpha') == '2', 'the gated work is still there to grade'


async def test_without_a_grader_the_summary_says_so(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [_set('alpha', 2), _set('beta', 3)])
    assert 'NOT ACCEPTED' in summary and 'not graded' in summary


async def test_nothing_landed_is_nothing_to_grade(repo, db):
    fleet = Fleet(repo, grader=_grader(db, repo, PASS))
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [_set('alpha', 99), _set('beta', 99)])
    assert 'NOT ACCEPTED' in summary
    assert not fleet.of('CONSOLIDATION_GRADED')


async def test_the_grade_is_recorded_on_the_attempt_but_never_counts_for_it(repo, db):
    """A consolidation PASS is not the ticket's PASS: it must neither unblock
    a release nor use up the attempt's three evaluator passes."""
    from codingdude.execution import EVALUATOR_CAP, ExecutionStore, build_execution_toolset

    db._conn.execute(
        'INSERT INTO tickets (workdir, title, body, status, created_at, updated_at)'
        " VALUES (?, 't', '', 'todo', 'x', 'x')", (str(repo),))
    ticket = db._conn.execute('SELECT max(id) FROM tickets').fetchone()[0]
    store = ExecutionStore(db, str(repo))
    passes: list[str] = []

    class TicketEvaluator:
        async def evaluate(self, ticket_id, attempt_id, trigger, step_index=None):
            passes.append(trigger)
            record = {'trigger': trigger, 'verdict': 'NEEDS_WORK',
                      'findings': [], 'summary': 'no'}
            store.record_evaluation(attempt_id, record)
            return record

    tools = build_execution_toolset(
        store, 's1', evaluator=TicketEvaluator(), evaluator_blocking=True).tools
    await tools['claim_ticket'].function(ticket_id=ticket, plan_steps=['step'])
    attempt = store.resume_state(ticket)['id']

    for value in (2, 3, 4):
        grader = _grader(db, repo, PASS, session='s1')
        fleet = Fleet(repo, grader=grader)
        _git(repo, 'checkout', '-q', '.')
        await fleet.run(await fleet.plan('alpha', 'beta'),
                        [_set('alpha', value), _set('beta', value)])
    assert [e['trigger'] for e in store.evaluations(attempt)] == ['consolidation'] * 3
    assert 'release blocked' in await tools['release_ticket'].function(status='done')
    assert EVALUATOR_CAP == 3
    assert 'NEEDS_WORK' in await tools['evaluate_work'].function(ticket)
    assert passes == ['manual']


def test_evaluate_keeps_its_ticket_contract():
    import inspect

    from codingdude.evaluator import WorkEvaluator

    assert list(inspect.signature(WorkEvaluator.evaluate).parameters) == [
        'self', 'ticket_id', 'attempt_id', 'trigger', 'step_index']
