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
"""#504: sessions that run side by side never share a folder."""

import subprocess
from pathlib import Path

import pytest

from codingdude.project_key import project_key, project_root
from codingdude.session_copies import (
    copy_info,
    copy_note,
    drop_finished_copy,
    folder_for_run,
    session_folder,
    work_at_risk,
)
from codingdude.worktrees import (
    WorktreeError,
    build_worktree_toolset,
    create_worktree,
    leftover_worktrees,
)

SID = 'a1b2c3d4e5f60718'
COPY = 'session-a1b2c3d4e5f6'


def git(where, *args) -> str:
    return subprocess.run(
        ['git', *args], cwd=where, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '-b', 'main')
    git(root, 'config', 'user.name', 't')
    git(root, 'config', 'user.email', 't@t')
    (root / 'base.txt').write_text('base\n')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'init')
    return root


def commit(where, name='work.txt', text='work\n') -> None:
    (where / name).write_text(text)
    git(where, 'add', name)
    git(where, 'commit', '-m', name)


def test_the_first_run_gets_the_project_and_one_beside_it_a_copy(repo):
    assert folder_for_run(repo, SID, occupied=False) == repo
    copy = folder_for_run(repo, SID, occupied=True)
    assert copy == repo / '.codingdude-worktrees' / COPY
    assert (copy / 'base.txt').read_text() == 'base\n'
    assert session_folder(repo, SID) == copy
    assert copy_info(repo, SID) == {
        'path': f'.codingdude-worktrees/{COPY}', 'branch': f'codingdude/{COPY}'}
    assert git(repo, 'status', '--porcelain') == ''


def test_a_project_inside_a_repository_gets_the_same_folder_of_the_copy(repo):
    app = repo / 'apps' / 'web'
    app.mkdir(parents=True)
    commit(app, 'page.txt')
    copy = folder_for_run(app, SID, occupied=True)
    assert (copy / 'page.txt').exists()
    assert session_folder(app, SID) == copy
    assert project_root(copy) == app
    assert drop_finished_copy(app, SID)


def test_an_untouched_copy_goes_and_git_forgets_it(repo):
    folder_for_run(repo, SID, occupied=True)
    assert drop_finished_copy(repo, SID)
    assert COPY not in git(repo, 'worktree', 'list')
    assert COPY not in git(repo, 'branch', '--list')
    assert session_folder(repo, SID) == repo


@pytest.mark.parametrize('name', ['base.txt', 'new.txt', 'ignored.log'])
def test_unsaved_work_keeps_the_copy(repo, name):
    commit(repo, '.gitignore', '*.log\n')
    copy = folder_for_run(repo, SID, occupied=True)
    (copy / name).write_text('mine\n')
    assert 'unsaved work' in work_at_risk(repo, SID)
    assert not drop_finished_copy(repo, SID)
    assert (copy / name).read_text() == 'mine\n'
    # the project folder being free again does not take the session off its work
    assert folder_for_run(repo, SID, occupied=False) == copy


def test_an_empty_folder_a_program_held_open_does_not_block_the_next_copy(repo):
    (repo / '.codingdude-worktrees' / COPY / 'left').mkdir(parents=True)
    assert (folder_for_run(repo, SID, occupied=True) / 'base.txt').exists()


def test_caches_do_not_keep_a_copy(repo):
    copy = folder_for_run(repo, SID, occupied=True)
    (copy / '__pycache__').mkdir()
    (copy / '__pycache__' / 'x.pyc').write_text('')
    assert drop_finished_copy(repo, SID)


def test_unmerged_commits_keep_the_copy_until_they_are_merged(repo):
    copy = folder_for_run(repo, SID, occupied=True)
    commit(copy)
    assert 'not merged' in work_at_risk(repo, SID)
    assert not drop_finished_copy(repo, SID)
    git(repo, 'merge', f'codingdude/{COPY}')
    assert folder_for_run(repo, SID, occupied=False) == repo
    assert not copy.exists()
    assert (repo / 'work.txt').exists()


def test_commits_on_another_branch_in_the_copy_count_too(repo):
    copy = folder_for_run(repo, SID, occupied=True)
    git(copy, 'checkout', '-b', 'feature')
    commit(copy)
    assert not drop_finished_copy(repo, SID)
    git(copy, 'checkout', '--detach')
    git(copy, 'branch', '-D', 'feature')
    assert not drop_finished_copy(repo, SID)


def test_a_squash_merge_frees_the_copy_and_keeps_its_commits(repo):
    copy = folder_for_run(repo, SID, occupied=True)
    commit(copy)
    sha = git(copy, 'rev-parse', 'HEAD').strip()
    git(repo, 'merge', '--squash', f'codingdude/{COPY}')
    git(repo, 'commit', '-m', 'squashed')
    commit(repo, 'later.txt')
    assert drop_finished_copy(repo, SID)
    assert f'codingdude/{COPY}-merged-{sha[:7]}' in git(repo, 'branch', '--contains', sha)
    # and the name is free for the next copy
    assert folder_for_run(repo, SID, occupied=True) == copy


def test_a_copy_that_holds_other_copies_is_kept(repo):
    copy = folder_for_run(repo, SID, occupied=True)
    create_worktree(copy, 'inner')
    assert work_at_risk(repo, SID) == 'it holds other copies'


def test_without_a_commit_there_is_nothing_to_copy(tmp_path):
    with pytest.raises(WorktreeError, match='commit'):
        folder_for_run(tmp_path, SID, occupied=True)


async def test_the_agent_is_not_told_to_remove_another_sessions_copy(repo):
    folder_for_run(repo, SID, occupied=True)
    assert leftover_worktrees(repo) == []
    remove = build_worktree_toolset(repo).tools['worktree_remove'].function
    assert 'another session' in await remove(name=COPY)
    assert session_folder(repo, SID) != repo


def test_tickets_notes_and_memory_stay_with_the_project(repo, db):
    from codingdude.execution import ExecutionStore
    from codingdude.memory import MemoryStore
    from codingdude.projectnotes import ProjectNoteStore
    from codingdude.roadmap import RoadmapStore

    copy = str(folder_for_run(repo, SID, occupied=True))
    project = str(repo)
    assert project_key(copy) == project
    assert project_key(project) == project

    tid = RoadmapStore(db).create_ticket(copy, 'from the copy')
    assert [t['id'] for t in RoadmapStore(db).list_tickets(project)] == [tid]
    ExecutionStore(db, copy).claim(tid, SID)
    with pytest.raises(ValueError, match='already claimed'):
        ExecutionStore(db, project).claim(tid, 'other')
    ProjectNoteStore(db).add(copy, 'a note')
    assert ProjectNoteStore(db).list(project)[0]['content'] == 'a note'
    MemoryStore(db).add('a fact', scope='workdir', workdir=copy)
    assert MemoryStore(db).retrieve(project, 'fact')[0]['content'] == 'a fact'


def test_closing_a_ticket_from_the_copy_records_the_copys_commit(repo, db):
    from codingdude.roadmap import RoadmapStore

    copy = folder_for_run(repo, SID, occupied=True)
    commit(copy)
    store = RoadmapStore(db)
    tid = store.create_ticket(str(copy), 't')
    store.update_ticket(str(copy), tid, status='done')
    sha = git(copy, 'rev-parse', '--short', 'HEAD').strip()
    assert store.list_tickets(str(repo))[0]['commit_sha'] == sha


def test_untracked_project_settings_and_the_kill_switch_reach_the_copy(repo):
    from codingdude.config import load_project_config
    from codingdude.operator_files import stop_requested

    copy = folder_for_run(repo, SID, occupied=True)
    (repo / '.codingdude.toml').write_text('shell = "powershell"\n')
    assert load_project_config(copy) == {'shell': 'powershell'}
    assert not stop_requested(copy)
    (repo / 'AGENT_STOP').write_text('')
    assert stop_requested(copy)


def test_only_a_session_in_a_copy_is_told_about_it(repo):
    assert copy_note(repo) == ''
    note = copy_note(folder_for_run(repo, SID, occupied=True))
    assert f'codingdude/{COPY}' in note and str(repo) in note
    # an agent's own copy is not a session's
    assert project_root(create_worktree(repo, 'spike')) != repo
