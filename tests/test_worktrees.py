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
"""Worktree isolation: create, list, merge lifecycle via git."""

import subprocess

import pytest

from codingdude.worktrees import build_worktree_toolset


def git(workdir, *args):
    subprocess.run(['git', *args], cwd=workdir, capture_output=True, check=True,
                   env={'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
                        'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
                        'PATH': __import__('os').environ['PATH']})


@pytest.fixture
def repo(tmp_path):
    workdir = tmp_path / 'repo'
    workdir.mkdir()
    git(workdir, 'init', '-b', 'main')
    git(workdir, 'config', 'user.name', 't')
    git(workdir, 'config', 'user.email', 't@t')
    (workdir / 'base.txt').write_text('base\n')
    git(workdir, 'add', '.')
    git(workdir, 'commit', '-m', 'init')
    return workdir


async def test_create_worktree(repo):
    toolset = build_worktree_toolset(repo)
    result = await toolset.tools['worktree_create'].function(name='feature')
    assert 'worktree ready' in result
    assert (repo / '.codingdude-worktrees' / 'feature' / 'base.txt').exists()
    branch = subprocess.run(['git', 'branch', '--list', 'codingdude/feature'],
                            cwd=repo, capture_output=True, text=True)
    assert 'codingdude/feature' in branch.stdout


async def test_create_existing_fails_cleanly(repo):
    toolset = build_worktree_toolset(repo)
    await toolset.tools['worktree_create'].function(name='dup')
    result = await toolset.tools['worktree_create'].function(name='dup')
    assert 'error:' in result


async def test_no_commits_fails_cleanly(tmp_path):
    toolset = build_worktree_toolset(tmp_path)
    result = await toolset.tools['worktree_create'].function(name='x')
    assert 'initial commit' in result


async def test_list_worktrees(repo):
    toolset = build_worktree_toolset(repo)
    await toolset.tools['worktree_create'].function(name='listed')
    listing = await toolset.tools['worktree_list'].function()
    assert 'listed' in listing


async def test_merge_gated_by_approvals(repo):
    """M11: worktree_merge mutates the main tree — with an interactive
    policy that denies, merge must not run git at all."""
    from codingdude.approvals import ApprovalPolicy
    from codingdude.worktrees import build_worktree_toolset

    policy = ApprovalPolicy(ask=_deny)
    toolset = build_worktree_toolset(repo, approvals=policy)
    import pytest as _pytest
    from pydantic_ai import ModelRetry, UnexpectedModelBehavior

    # Setup: create the worktree with a permissive policy (create is gated
    # too now, but this test is about merge).
    setup = build_worktree_toolset(repo, approvals=ApprovalPolicy(ask=_allow))
    await setup.tools['worktree_create'].function(name='m')
    with _pytest.raises((ModelRetry, UnexpectedModelBehavior)):
        await toolset.tools['worktree_merge'].function(name='m')


async def _deny(command):
    return 'deny'


async def _allow(command):
    return 'approve'


async def test_merge_gated_headless_aborts(repo):
    """Headless (no ask callback): merge raises GateRequired per ADR-0003."""
    from codingdude.approvals import ApprovalPolicy
    from codingdude.tools import GateRequired
    from codingdude.worktrees import build_worktree_toolset

    toolset = build_worktree_toolset(repo, approvals=ApprovalPolicy())
    setup = build_worktree_toolset(repo, approvals=ApprovalPolicy(ask=_allow))
    await setup.tools['worktree_create'].function(name='m2')
    import pytest as _pytest

    with _pytest.raises(GateRequired):
        await toolset.tools['worktree_merge'].function(name='m2')


async def test_refactor_and_worktree_attached_in_build_all(tmp_path, monkeypatch):
    """M11: rename_symbol + worktree tools reach a real engine toolset."""
    from codingdude.config import Config
    from codingdude.db import Database
    from codingdude.plugins import PluginContext, build_all

    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr('codingdude.mcp_config.ensure_default_mcp', lambda *_: None)
    monkeypatch.setattr('codingdude.plugins.merged_mcp_server_names', lambda *_: [])
    ctx = PluginContext(
        workdir=tmp_path, config=Config.defaults(), db=Database.connect(home),
        session_id='s11', home=home,
    )
    toolsets = await build_all(ctx)
    names = {t.name for ts in toolsets for t in getattr(ts, 'tools', {}).values()}
    assert {'rename_symbol', 'worktree_create', 'worktree_merge', 'worktree_list'} <= names


def test_remove_worktree_cleans_branch_and_dir(repo):
    from codingdude.worktrees import create_worktree, remove_worktree

    create_worktree(repo, 'rm-me')
    assert (repo / '.codingdude-worktrees' / 'rm-me').exists()
    remove_worktree(repo, 'rm-me')
    assert not (repo / '.codingdude-worktrees' / 'rm-me').exists()
    import subprocess
    branches = subprocess.run(['git', 'branch', '--list', 'codingdude/rm-me'],
                              cwd=repo, capture_output=True, text=True)
    assert branches.stdout.strip() == ''


def test_create_worktree_git_failure_is_clean(repo):
    """git refusing (branch exists, dir gone) must raise WorktreeError with
    git's stderr - never a raw CalledProcessError (CI: exit 255 crash)."""
    import shutil
    import subprocess

    from codingdude.worktrees import WorktreeError, create_worktree

    create_worktree(repo, 'clash')
    shutil.rmtree(repo / '.codingdude-worktrees' / 'clash')
    subprocess.run(['git', 'worktree', 'prune'], cwd=repo, capture_output=True)
    with pytest.raises(WorktreeError, match='git worktree add failed'):
        create_worktree(repo, 'clash')


async def test_create_gated_by_approvals(repo):
    """Orphan-toolsets guard: worktree_create creates a branch + worktree —
    an interactive policy that denies must prevent it."""
    from codingdude.approvals import ApprovalPolicy
    from codingdude.worktrees import build_worktree_toolset

    policy = ApprovalPolicy(ask=_deny)
    toolset = build_worktree_toolset(repo, approvals=policy)
    import pytest as _pytest
    from pydantic_ai import ModelRetry

    with _pytest.raises(ModelRetry):
        await toolset.tools['worktree_create'].function(name='gated')
    assert not (repo / '.codingdude-worktrees' / 'gated').exists()


async def test_create_gated_headless_aborts(repo):
    """Headless (no ask callback): create raises GateRequired per ADR-0003."""
    from codingdude.approvals import ApprovalPolicy
    from codingdude.tools import GateRequired
    from codingdude.worktrees import build_worktree_toolset

    toolset = build_worktree_toolset(repo, approvals=ApprovalPolicy())
    with pytest.raises(GateRequired):
        await toolset.tools['worktree_create'].function(name='m3')


def test_remove_worktree_takes_the_files_git_leaves_behind(repo):
    """Git for Windows gives up on a path past 260 characters, after it has
    forgotten the worktree: a subagent's 13,550 installed files stayed."""
    import os

    from codingdude.worktrees import create_worktree, remove_worktree

    path = create_worktree(repo, 'deep')
    deep = str(path.resolve() / '.venv' / ('d' * 120) / ('e' * 120))
    if os.name == 'nt':
        deep = '\\\\?\\' + deep
    os.makedirs(deep)
    with open(os.path.join(deep, 'long.py'), 'w', encoding='utf-8') as f:
        f.write('x = 1\n')

    remove_worktree(repo, 'deep')

    assert not path.exists()


def test_existing_worktree_by_name_and_missing(repo):
    from codingdude.worktrees import WorktreeError, create_worktree, existing_worktree

    path = create_worktree(repo, 'feature')
    assert existing_worktree(repo, 'feature') == path
    assert existing_worktree(repo, str(path)) == path
    with pytest.raises(WorktreeError, match='missing'):
        existing_worktree(repo, 'missing')


def test_existing_worktree_not_a_worktree_raises(repo):
    from codingdude.worktrees import WorktreeError, existing_worktree

    plain = repo / 'plain'
    plain.mkdir()
    with pytest.raises(WorktreeError, match='not a git worktree'):
        existing_worktree(repo, str(plain))


def test_branch_worktree_creates_for_unattached_branch(repo):
    from codingdude.worktrees import branch_worktree

    git(repo, 'branch', 'feature')
    path = branch_worktree(repo, 'feature')
    assert path == repo / '.codingdude-worktrees' / 'feature'
    assert (path / '.git').exists()


def test_branch_worktree_reuses_attached_branch(repo):
    from codingdude.worktrees import branch_worktree, create_worktree

    path = create_worktree(repo, 'feature')
    assert branch_worktree(repo, 'codingdude/feature') == path


def test_branch_worktree_unknown_branch_raises(repo):
    from codingdude.worktrees import WorktreeError, branch_worktree

    with pytest.raises(WorktreeError, match='unknown-branch'):
        branch_worktree(repo, 'unknown-branch')


def _worktree_list(repo):
    return subprocess.run(  # nosec B603 B607 - fixed argv, test repo only
        ['git', 'worktree', 'list'], cwd=repo,
        capture_output=True, text=True).stdout


def test_a_worktree_outside_the_project_folder_is_refused(repo, tmp_path):
    from codingdude.worktrees import WorktreeError, existing_worktree

    outside = tmp_path / 'outside'
    outside.mkdir()
    before = _worktree_list(repo)
    with pytest.raises(WorktreeError, match='project folder'):
        existing_worktree(repo, str(outside))
    assert _worktree_list(repo) == before


def test_a_branch_checked_out_outside_the_project_folder_is_refused(repo, tmp_path):
    from codingdude.worktrees import WorktreeError, branch_worktree

    outside = tmp_path / 'outside-branch'
    git(repo, 'worktree', 'add', str(outside), '-b', 'outside')
    with pytest.raises(WorktreeError, match='project folder'):
        branch_worktree(repo, 'outside')


async def test_leftover_copy_is_listed_and_removed_in_one_call(repo):
    from codingdude.worktrees import leftover_worktrees

    toolset = build_worktree_toolset(repo)
    await toolset.tools['worktree_create'].function(name='crashed')
    assert 'crashed' in leftover_worktrees(repo)
    result = await toolset.tools['worktree_remove'].function(name='crashed')
    assert 'removed' in result
    assert 'crashed' not in leftover_worktrees(repo)
    assert 'crashed' not in _worktree_list(repo)
    assert not (repo / '.codingdude-worktrees' / 'crashed').exists()


def test_leftover_copies_are_named_for_the_next_start(repo):
    from codingdude.kickoff import leftover_copies_block
    from codingdude.worktrees import create_worktree, leftover_worktrees

    create_worktree(repo, 'left-by-crash')
    copies = leftover_worktrees(repo)
    assert copies == ['left-by-crash']
    block = leftover_copies_block(copies)
    assert 'left-by-crash' in block and 'worktree_remove' in block
    assert leftover_copies_block([]) == ''


@pytest.mark.parametrize('git_removes_it', [True, False])
def test_remove_worktree_leaves_nothing_in_gits_list(repo, monkeypatch, git_removes_it):
    """#506: when git cannot remove the folder and the fallback does, git must
    still forget the worktree, or its branch cannot be deleted either."""
    from codingdude import worktrees

    path = worktrees.create_worktree(repo, 'gone')
    real = worktrees._git
    if not git_removes_it:
        monkeypatch.setattr(worktrees, '_git', lambda wd, *a, check=True: (
            '' if a[:2] == ('worktree', 'remove') else real(wd, *a, check=check)))

    worktrees.remove_worktree(repo, 'gone')

    assert not path.exists()
    assert 'gone' not in real(repo, 'worktree', 'list')
    assert 'gone' not in real(repo, 'branch', '--list')
