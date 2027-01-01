# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""R13-isolated-delegation: the evaluator grades the tree the work landed in.

Seams: the `copy` keyword on WorkEvaluator.evaluate (a worktree path or
branch name resolved through worktrees.branch_worktree/existing_worktree),
the graded-tree record fields (graded_workdir / graded_commit), the tree
section in the grading prompt, the wrong-tree refusal before any model
spend, and the empty-assembled-diff refusal on evaluate_consolidation.
"""

from helpers import scripted
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from test_lane import _git, _init_repo

from codingdude.db import Database
from codingdude.execution import ExecutionStore
from codingdude.worktrees import branch_worktree


def _store(home, workdir):
    return ExecutionStore(Database.connect(home), str(workdir))


def _ticket(home, workdir):
    from codingdude.roadmap import RoadmapStore

    return RoadmapStore(Database.connect(home)).create_ticket(
        str(workdir), 'eval ticket', 'body: fix the thing')


def _prompt_text(messages) -> str:
    """The user-prompt text of the evaluator session (UserPromptPart)."""
    from pydantic_ai.messages import UserPromptPart

    return ' '.join(
        str(p.content)
        for m in messages
        for p in m.parts
        if isinstance(p, UserPromptPart)
    )


def _verdict_model(verdict='PASS'):
    """Scripted evaluator model: calls submit_verdict on its first turn."""

    def fn(messages, info):
        if not any(
            isinstance(p, ToolCallPart) for m in messages for p in m.parts
        ):
            return ModelResponse(parts=[ToolCallPart(
                tool_name='submit_verdict',
                args={'verdict': verdict, 'findings': [],
                      'summary': 'ok'},
            )])
        return ModelResponse(parts=[TextPart(content='verdict submitted')])

    return scripted(fn)


async def test_grades_the_real_tree_and_names_it(home, workdir):
    """A git repo with a real change grades as before, and the record carries
    graded_workdir and graded_commit."""
    from codingdude.evaluator import WorkEvaluator

    store = _store(home, workdir)
    tid = _ticket(home, workdir)
    attempt = store.claim(tid, 's1', plan_steps=['step'])
    _init_repo(workdir)
    (workdir / 'README.md').write_text('# demo\nhello world\n')

    evaluator = WorkEvaluator(
        db=Database.connect(home), workdir=workdir,
        model=_verdict_model(), db_session='s1',
    )
    record = await evaluator.evaluate(tid, attempt['id'], trigger='release')
    assert record['verdict'] == 'PASS'
    assert record['graded_workdir'] == str(workdir)
    assert record['graded_commit'] == _git(workdir, 'rev-parse', 'HEAD')
    assert record['trigger'] == 'release'


async def test_empty_diff_refuses_before_model_spend(home, workdir):
    """A git repo with no changes since base and nothing untracked: the model
    is not called; the record is NO_VERDICT with the wrong-tree summary."""
    from codingdude.evaluator import WorkEvaluator

    store = _store(home, workdir)
    tid = _ticket(home, workdir)
    attempt = store.claim(tid, 's1', plan_steps=['step'])
    _init_repo(workdir)
    _git(workdir, 'add', '-A')
    _git(workdir, '-c', 'user.email=t@t', '-c', 'user.name=t',
         'commit', '-q', '-m', 'work')

    calls = []

    def fn(messages, info):
        calls.append(True)
        return ModelResponse(parts=[TextPart(content='should never run')])

    evaluator = WorkEvaluator(
        db=Database.connect(home), workdir=workdir,
        model=scripted(fn), db_session='s1',
    )
    record = await evaluator.evaluate(tid, attempt['id'], trigger='release')
    assert calls == []
    assert record['verdict'] == 'NO_VERDICT'
    assert 'wrong tree / not gradeable' in record['summary']
    assert record['findings'] == []
    assert record['trigger'] == 'release'
    persisted = store.evaluations(attempt['id'])
    assert persisted[-1]['verdict'] == 'NO_VERDICT'


async def test_copy_grades_the_copy_and_names_it(home, workdir):
    """evaluate(..., copy=<a branch whose worktree is not the session workdir>)
    grades that copy: the prompt carries the copy's diff line, and
    graded_workdir is the copy's path."""
    from codingdude.evaluator import WorkEvaluator

    store = _store(home, workdir)
    tid = _ticket(home, workdir)
    attempt = store.claim(tid, 's1', plan_steps=['step'])
    _init_repo(workdir)
    # A branch, not checked out here: branch_worktree gives it its own tree.
    _git(workdir, 'branch', 'feature')
    worktree_path = branch_worktree(workdir, 'feature')
    (worktree_path / 'README.md').write_text(
        '# demo\nhello world\nCOPY-MARKER\n')

    seen = {}

    def fn(messages, info):
        if not any(
            isinstance(p, ToolCallPart) for m in messages for p in m.parts
        ):
            seen['prompt'] = _prompt_text(messages)
            return ModelResponse(parts=[ToolCallPart(
                tool_name='submit_verdict',
                args={'verdict': 'PASS', 'findings': [], 'summary': 'ok'},
            )])
        return ModelResponse(parts=[TextPart(content='done')])

    evaluator = WorkEvaluator(
        db=Database.connect(home), workdir=workdir,
        model=scripted(fn), db_session='s1',
    )
    record = await evaluator.evaluate(
        tid, attempt['id'], trigger='release', copy='feature')
    assert record['verdict'] == 'PASS'
    assert record['graded_workdir'] == str(worktree_path)
    assert record['graded_workdir'] != str(workdir)
    assert record['graded_commit'] == _git(worktree_path, 'rev-parse', 'HEAD')
    assert 'COPY-MARKER' in seen['prompt']


class _StubEvaluator:
    def __init__(self):
        self.calls = []

    async def evaluate(self, ticket_id, attempt_id, trigger, step_index=None, copy=''):
        self.calls.append({'ticket_id': ticket_id, 'attempt_id': attempt_id,
                          'trigger': trigger, 'step_index': step_index,
                          'copy': copy})
        return {'trigger': trigger, 'verdict': 'PASS',
                'findings': [], 'summary': 'ok'}


async def _call(toolset, name, **args):
    return await toolset.tools[name].function(**args)


async def test_evaluate_work_passes_worktree_copy_through(home, workdir):
    from codingdude.execution import build_execution_toolset

    store = _store(home, workdir)
    tid = _ticket(home, workdir)
    stub = _StubEvaluator()
    ts = build_execution_toolset(store, 's1', evaluator=stub)
    await _call(ts, 'claim_ticket', ticket_id=tid, plan_steps=['step'])
    result = await _call(ts, 'evaluate_work', ticket_id=tid, worktree='/some/path')
    assert stub.calls[-1]['copy'] == '/some/path'
    assert 'PASS' in result


async def test_evaluate_work_passes_branch_copy_through(home, workdir):
    from codingdude.execution import build_execution_toolset

    store = _store(home, workdir)
    tid = _ticket(home, workdir)
    stub = _StubEvaluator()
    ts = build_execution_toolset(store, 's1', evaluator=stub)
    await _call(ts, 'claim_ticket', ticket_id=tid, plan_steps=['step'])
    result = await _call(ts, 'evaluate_work', ticket_id=tid, branch='feature')
    assert stub.calls[-1]['copy'] == 'feature'
    assert 'PASS' in result


async def test_evaluate_work_refuses_both_branch_and_worktree(home, workdir):
    from codingdude.execution import build_execution_toolset

    store = _store(home, workdir)
    tid = _ticket(home, workdir)
    stub = _StubEvaluator()
    ts = build_execution_toolset(store, 's1', evaluator=stub)
    await _call(ts, 'claim_ticket', ticket_id=tid, plan_steps=['step'])
    result = await _call(ts, 'evaluate_work', ticket_id=tid,
                         branch='x', worktree='y')
    assert stub.calls == []
    assert 'branch' in result and 'worktree' in result
