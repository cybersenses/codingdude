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
"""`evaluate(copy=...)`: a branch name is a branch, even when a worktree
directory of the same name exists."""

from __future__ import annotations

from test_evaluator_tree import _git, _init_repo, _prompt_text, _store, _ticket

from codingdude.db import Database
from codingdude.worktrees import create_worktree


async def test_copy_prefers_branch_over_worktree_dir_named_like_branch(home, workdir):
    """Branch `x` and `.codingdude-worktrees/x` holding another branch:
    copy='x' grades the branch `x` tree, not the directory."""
    from codingdude.evaluator import WorkEvaluator

    store = _store(home, workdir)
    tid = _ticket(home, workdir)
    attempt = store.claim(tid, 's1', plan_steps=['step'])
    _init_repo(workdir)
    _git(workdir, 'checkout', '-b', 'x')
    (workdir / 'README.md').write_text('# demo\nX-BRANCH-MARKER\n')
    worktree_path = create_worktree(workdir, 'x')
    (worktree_path / 'README.md').write_text('# demo\nX-WORKTREE-MARKER\n')

    seen = {}

    def fn(messages, info):
        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

        if not any(isinstance(p, ToolCallPart) for m in messages for p in m.parts):
            seen['prompt'] = _prompt_text(messages)
            return ModelResponse(parts=[ToolCallPart(
                tool_name='submit_verdict',
                args={'verdict': 'PASS', 'findings': [], 'summary': 'ok'},
            )])
        return ModelResponse(parts=[TextPart(content='done')])

    from helpers import scripted

    evaluator = WorkEvaluator(
        db=Database.connect(home), workdir=workdir,
        model=scripted(fn), db_session='s1',
    )
    record = await evaluator.evaluate(
        tid, attempt['id'], trigger='release', copy='x')
    assert record['verdict'] == 'PASS'
    assert record['graded_workdir'] == str(workdir)
    assert record['graded_workdir'] != str(worktree_path)
    assert record['graded_commit'] == _git(workdir, 'rev-parse', 'HEAD')
    assert 'X-BRANCH-MARKER' in seen['prompt']
