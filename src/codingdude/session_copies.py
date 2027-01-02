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
"""One code copy per session, for sessions that run side by side (#504).

Two runs in one project folder would edit the same files. The first run keeps
the project folder; a run that starts while it is occupied gets
`<project>/.codingdude-worktrees/session-<id>` on branch
`codingdude/session-<id>`. The name follows from the session id, so a later
turn, the web screen and a restarted server all find the same copy without a
record that could go stale.

The copy holds files only. The session, its tickets, notes and memory still
belong to the project: every store asks `project_key` which folder that is.

A copy is removed only when nothing in it could be lost (`work_at_risk`).
"""

import logging
import shutil
import subprocess
import threading
from pathlib import Path

from .project_key import SESSION_PREFIX, WORKTREE_DIRNAME, project_root
from .worktrees import (
    BRANCH_PREFIX,
    WorktreeError,
    create_worktree,
    remove_worktree,
)

logger = logging.getLogger(__name__)

#: Folders and files a run makes again by itself. Anything else git does not
#: track counts as work: a deleted note cannot be made again.
_REGENERATED = frozenset({
    '.venv', 'venv', 'node_modules', '__pycache__', '.pytest_cache',
    '.mypy_cache', '.ruff_cache', '.codegraph',
})

#: Serialises choosing a folder and removing one. Two runs started at the same
#: moment must not both find the project folder free, and a copy must not be
#: removed while a run is being started in it.
folder_lock = threading.RLock()


def copy_name(session_id: str) -> str:
    """The copy's folder name. Twelve characters keep paths short on Windows."""
    return f'{SESSION_PREFIX}{session_id[:12]}'


def _git(workdir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', *args], cwd=workdir, capture_output=True, text=True,
        encoding='utf-8', errors='replace', timeout=120)


def _copy_root(project: Path, session_id: str) -> Path:
    return project / WORKTREE_DIRNAME / copy_name(session_id)


def _inside_copy(project: Path, copy: Path) -> Path:
    """Where in the copy the project is: git copies the whole repository, and
    the project may be a folder in it."""
    for root in (project, *project.parents):
        if (root / '.git').exists():
            return copy / project.relative_to(root)
    return copy


def session_folder(project: str | Path, session_id: str) -> Path:
    """The folder a session's files are in: its own copy when it has one."""
    project = Path(project)
    copy = _copy_root(project, session_id)
    return _inside_copy(project, copy) if (copy / '.git').exists() else project


def copy_info(project: str | Path, session_id: str) -> dict | None:
    """What the web screen shows about a session's copy, or None without one."""
    copy = _copy_root(Path(project), session_id)
    if not (copy / '.git').exists():
        return None
    return {
        'path': f'{WORKTREE_DIRNAME}/{copy.name}',
        'branch': f'{BRANCH_PREFIX}{copy.name}',
    }


def _ignore_copies(project: Path) -> None:
    """Keep the copies out of the project's own `git status`, without touching
    a file the project tracks."""
    if _git(project, 'check-ignore', '-q', f'{WORKTREE_DIRNAME}/x').returncode == 0:
        return
    found = _git(project, 'rev-parse', '--git-path', 'info/exclude')
    if found.returncode != 0:
        return
    exclude = project / found.stdout.strip()
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open('a', encoding='utf-8') as fh:
        fh.write(f'\n{WORKTREE_DIRNAME}/\n')


def _merged(project: Path, commit: str) -> str:
    """How `commit` is already in the project: 'ancestor', 'content' (a squash
    merge: merging it again would change nothing), or '' when it is not."""
    how = ''
    for ref in ('HEAD', 'main', 'master', 'origin/main', 'origin/master'):
        target = _git(project, 'rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}')
        if target.returncode != 0:
            continue
        tip = target.stdout.strip()
        if _git(project, 'merge-base', '--is-ancestor', commit, tip).returncode == 0:
            return 'ancestor'
        tree = _git(project, 'rev-parse', f'{tip}^{{tree}}').stdout.strip()
        again = _git(project, 'merge-tree', '--write-tree', tip, commit)
        if again.returncode == 0 and again.stdout.strip() == tree:
            how = 'content'
    return how


def work_at_risk(project: Path, session_id: str) -> str:
    """What removing this session's copy would lose; '' when nothing.

    Anything git cannot answer counts as work, so a failure keeps the copy.
    """
    copy = _copy_root(project, session_id)
    nested = _inside_copy(project, copy) / WORKTREE_DIRNAME
    if nested.is_dir() and any(nested.iterdir()):
        return 'it holds other copies'
    status = _git(copy, 'status', '--porcelain', '-z', '--ignored')
    if status.returncode != 0:
        return 'git cannot read it'
    for entry in status.stdout.split('\0'):
        path = Path(entry[3:])
        known = entry[:2] in ('??', '!!') and (
            path.suffix == '.pyc' or _REGENERATED.intersection(path.parts))
        if entry and not known:
            return f'unsaved work: {entry[3:] or entry}'
    for ref in ('HEAD', f'refs/heads/{BRANCH_PREFIX}{copy.name}'):
        tip = _git(copy, 'rev-parse', '--verify', '--quiet', ref)
        if tip.returncode != 0:
            if ref == 'HEAD':
                return 'git cannot read it'
            continue  # the session renamed or deleted its first branch
        if not _merged(project, tip.stdout.strip()):
            return f'commits that are not merged ({ref.removeprefix("refs/heads/")})'
    return ''


def drop_finished_copy(project: Path, session_id: str) -> bool:
    """Remove a session's copy when nothing in it can be lost. True if gone."""
    copy = _copy_root(project, session_id)
    with folder_lock:
        if not (copy / '.git').exists():
            return not copy.exists()
        reason = work_at_risk(project, session_id)
        if reason:
            logger.info('SESSION_COPY_KEPT %s: %s', copy, reason)
            return False
        branch = f'{BRANCH_PREFIX}{copy.name}'
        tip = _git(project, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}')
        if tip.returncode == 0:
            sha = tip.stdout.strip()
            if _merged(project, sha) != 'ancestor':
                # A squash merge has the content, not the commits: keep those
                # under another name, and free this one for the next copy.
                _git(project, 'branch', '-M', branch, f'{branch}-merged-{sha[:7]}')
        remove_worktree(project, copy.name)
        logger.info('SESSION_COPY_REMOVED %s', copy)
        return not copy.exists()


def folder_for_run(project: Path, session_id: str, occupied: bool) -> Path:
    """Where this run works. Call it while holding `folder_lock`.

    A session with unmerged work in its copy goes on there. Otherwise the run
    gets the project folder, or a new copy when another run is `occupied`-ing
    it. Raises WorktreeError when a copy is needed and git cannot make one.
    """
    copy = _copy_root(project, session_id)
    if not drop_finished_copy(project, session_id) and (copy / '.git').exists():
        return _inside_copy(project, copy)
    if not occupied:
        return project
    if copy.exists():
        # What Windows held open when the copy was removed, a program's working
        # folder mostly. Git has let go of it and nothing in it was at risk.
        shutil.rmtree(copy, ignore_errors=True)
    if copy.exists():
        raise WorktreeError(f'the old folder {copy} is still in use; close '
                            'the program that uses it and try again')
    _ignore_copies(project)
    create_worktree(project, copy.name)
    logger.info('SESSION_COPY_CREATED %s', copy)
    return _inside_copy(project, copy)


def copy_note(workdir: Path) -> str:
    """What the agent must know when it works in a copy; '' when it does not."""
    project = project_root(workdir)
    if project == Path(workdir):
        return ''
    name = Path(workdir).relative_to(project / WORKTREE_DIRNAME).parts[0]
    return (
        '## Your own copy of the project\n'
        f'Another session was working in {project}, so this session works in '
        f'its own copy, {workdir}, on branch {BRANCH_PREFIX}{name}. Read and '
        'change files only here. It started from the last commit, so changes '
        'that were not committed in the project folder are not in it, and '
        'installed packages may be missing. Tickets, notes and memory are '
        'shared with the project. Commit your finished work on this branch, '
        'and tell the user it still has to be merged into the project.'
    )
