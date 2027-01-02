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
"""Git worktree isolation: run a session in an isolated worktree + branch so
parallel sessions on the same repo never collide, and experimental changes
merge back only when the user is satisfied.

Layout: `<repo>/.codingdude-worktrees/<name>/` with branch
`codingdude/<name>`. The main checkout is never touched until you merge.
"""

import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic_ai.toolsets import FunctionToolset

from .project_key import SESSION_PREFIX, WORKTREE_DIRNAME
from .tools import scrubbed_env

BRANCH_PREFIX = 'codingdude/'


def _git(workdir: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ['git', *args], cwd=workdir, capture_output=True, text=True, check=check
    )
    return result.stdout.strip()


class WorktreeError(Exception):
    """Raised when a git worktree operation fails."""
    pass


def _inside_project(workdir: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(workdir.resolve())
        return True
    except ValueError:
        return False


def _refuse_outside(workdir: Path, path: Path) -> None:
    if not _inside_project(workdir, path):
        raise WorktreeError(
            f'{path} is outside the project folder {workdir.resolve()}; '
            'code copies must stay inside the project folder '
            f'({WORKTREE_DIRNAME}/)')


def _uncommitted(workdir: Path) -> str | None:
    """A commit on no branch holding the tree as it is now, or None when it is
    just `HEAD`. Neither the user's index nor any of their branches changes."""
    from .execution import content_tree

    tree = content_tree(str(workdir))
    if tree is None or tree == _git(
            workdir, 'rev-parse', 'HEAD^{tree}', check=False):
        return None
    return _git(
        workdir, '-c', 'user.name=CodingDude', '-c', 'user.email=codingdude@localhost',
        'commit-tree', tree, '-p', 'HEAD', '-m', 'work in progress', check=False) or None


def create_worktree(workdir: Path, name: str, start: str | None = None) -> Path:
    """Create `.codingdude-worktrees/<name>` worktree on branch
    `codingdude/<name>`. Fails cleanly when the repo has no commits (nothing
    to isolate yet), the worktree already exists, or git refuses (its stderr
    is carried in the message). One retry absorbs transient Windows file
    locks (e.g. antivirus scanning the freshly created `.git` file).
    `start` is the commit it holds, `HEAD` when not given."""
    worktree_root = workdir / WORKTREE_DIRNAME
    worktree_path = worktree_root / name
    branch = f'{BRANCH_PREFIX}{name}'
    if worktree_path.exists():
        raise WorktreeError(f'worktree already exists: {worktree_path}')
    # `git worktree add` requires at least one commit on the repo
    probe = subprocess.run(
        ['git', 'rev-parse', 'HEAD'], cwd=workdir, capture_output=True, text=True
    )
    if probe.returncode != 0:
        raise WorktreeError(
            'the repository has no commits yet — make an initial commit first'
        )
    last_error = ''
    for attempt in range(2):
        result = subprocess.run(
            ['git', 'worktree', 'add', '-b', branch, str(worktree_path),
             *([start] if start else [])],
            cwd=workdir, capture_output=True, text=True,
        )
        if result.returncode == 0:
            return worktree_path
        last_error = (result.stderr or result.stdout).strip()
        if attempt == 0:
            time.sleep(0.5)
    raise WorktreeError(f'git worktree add failed: {last_error}')


def remove_worktree(workdir: Path, name: str) -> None:
    """Force-remove `.codingdude-worktrees/<name>` and its branch. Delegation
    teardown (R13): safe on absent paths, never raises."""
    path = workdir / WORKTREE_DIRNAME / name
    if path.exists():
        _git(workdir, 'worktree', 'remove', '--force', str(path), check=False)
    if path.exists():
        # Git for Windows stops at a path past 260 characters, common in an
        # installed environment, when it has already forgotten the worktree.
        target = str(path.resolve())
        shutil.rmtree('\\\\?\\' + target if os.name == 'nt' else target,
                      ignore_errors=True)
    # Last, whichever way the files went: git names a worktree until its folder
    # is gone and pruned, and refuses to delete a branch it still names (#506).
    _git(workdir, 'worktree', 'prune', check=False)
    _git(workdir, 'branch', '-D', f'{BRANCH_PREFIX}{name}', check=False)


def _worktree_name(branch: str) -> str:
    """The `.codingdude-worktrees/<name>` name for a branch: the leading
    `codingdude/` prefix dropped, non-alphanumeric runs replaced by `-`."""
    name = branch.removeprefix(BRANCH_PREFIX)
    return re.sub(r'[^A-Za-z0-9]+', '-', name)


def existing_worktree(workdir: Path, target: str) -> Path:
    """An existing worktree by name (`.codingdude-worktrees/<name>`) or by
    absolute path. Raises WorktreeError naming what was missing, and refuses a
    path outside the project folder before anything is created."""
    path = Path(target) if Path(target).is_absolute() else workdir / WORKTREE_DIRNAME / target
    _refuse_outside(workdir, path)
    if not path.is_dir():
        raise WorktreeError(f'worktree not found: {path}')
    if not (path / '.git').exists():
        raise WorktreeError(f'not a git worktree: {path}')
    return path


def branch_worktree(workdir: Path, branch: str) -> Path:
    """A worktree holding `branch`: reused when the branch is already checked
    out in a worktree, else created under .codingdude-worktrees/<name> with
    `git worktree add <path> <branch>`. Raises WorktreeError when the branch
    does not exist or is checked out outside the project folder."""
    ref = f'refs/heads/{branch}'
    if not _git(workdir, 'rev-parse', '--verify', '--quiet', ref, check=False):
        raise WorktreeError(f'branch does not exist: {branch}')
    out = _git(workdir, 'worktree', 'list', '--porcelain')
    for block in out.split('\n\n'):
        path = None
        branch_ref = None
        for line in block.splitlines():
            if line.startswith('worktree '):
                path = Path(line.removeprefix('worktree '))
            elif line.startswith('branch '):
                branch_ref = line.removeprefix('branch ')
        if branch_ref == ref and path is not None:
            _refuse_outside(workdir, path)
            return path
    path = workdir / WORKTREE_DIRNAME / _worktree_name(branch)
    _refuse_outside(workdir, path)
    _git(workdir, 'worktree', 'add', str(path), branch)
    return path


def leftover_worktrees(workdir: Path) -> list[str]:
    """Names of worktrees under `.codingdude-worktrees/` still in git's list.

    A crash can leave a copy behind; the next start lists these names and
    `worktree_remove(name)` removes one in a single call.
    """
    out = _git(workdir, 'worktree', 'list', '--porcelain', check=False)
    root = (workdir / WORKTREE_DIRNAME).resolve()
    names: list[str] = []
    for block in out.split('\n\n'):
        for line in block.splitlines():
            if not line.startswith('worktree '):
                continue
            path = Path(line.removeprefix('worktree ')).resolve()
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            if (rel.parts and path.is_dir()
                    and not rel.parts[0].startswith(SESSION_PREFIX)):
                names.append(rel.parts[0])
    return sorted(set(names))


@contextmanager
def delegation_worktree(workdir: Path, name: str) -> Iterator[tuple[Path, bool]]:
    """A worktree for one delegation: `(where to work, is it isolated)`.

    It holds the files as they are now, uncommitted work included: that is what
    the subagent is asked about and what its patch must fit. Torn down however the
    block ends, cancellation included. When git cannot provide one, the workdir
    itself and False.
    """
    try:
        path = create_worktree(workdir, name, _uncommitted(workdir))
    except WorktreeError:
        yield workdir, False
        return
    try:
        yield path, True
    finally:
        remove_worktree(workdir, name)


def build_worktree_toolset(workdir: Path, approvals=None) -> FunctionToolset:
    """`worktree_create` / `worktree_list` / `worktree_remove` / `worktree_merge`:
    the isolation lifecycle. merge runs `git merge` in the MAIN checkout — gated
    like other mutations of the main tree."""

    async def worktree_create(name: str) -> str:
        """Create `.codingdude-worktrees/<name>` on branch `codingdude/<name>`
        (gated: creating a branch mutates the repo like any other write)."""
        if approvals is not None:
            from .approvals import DENIED, NEEDS_GATE
            from .tools import _resolve_gate

            command = f'git worktree add {name}'
            decision = approvals.decide(command)
            if decision in (NEEDS_GATE, DENIED):
                await _resolve_gate(approvals, command, always=decision == DENIED)
        try:
            path = create_worktree(workdir, name)
        except WorktreeError as exc:
            return f'error: {exc}'
        return f'worktree ready: {path} (branch codingdude/{name})'

    async def worktree_list() -> str:
        result = subprocess.run(
            ['git', 'worktree', 'list', '--porcelain'],
            cwd=workdir, capture_output=True, text=True
        )
        out = []
        for block in result.stdout.split('\n\n'):
            for line in block.splitlines():
                if line.startswith('worktree '):
                    out.append(line.removeprefix('worktree '))
        return '\n'.join(out) or '(none)'

    async def worktree_remove(name: str) -> str:
        """Remove `.codingdude-worktrees/<name>` and its branch in one call
        (gated like create; the one call for a copy a crash left behind)."""
        if name.startswith(SESSION_PREFIX):
            return (f'error: {name} is the copy another session works in; '
                    'CodingDude removes it when its work is merged')
        if approvals is not None:
            from .approvals import DENIED, NEEDS_GATE
            from .tools import _resolve_gate

            command = f'git worktree remove {name}'
            decision = approvals.decide(command)
            if decision in (NEEDS_GATE, DENIED):
                await _resolve_gate(approvals, command, always=decision == DENIED)
        path = workdir / WORKTREE_DIRNAME / name
        _refuse_outside(workdir, path)
        if not path.exists():
            return f'error: worktree not found: {name}'
        remove_worktree(workdir, name)
        return f'worktree {name} removed'

    async def worktree_merge(name: str) -> str:
        """Merge `codingdude/<name>` into the current branch of the main
        checkout (gated like other main-tree mutations)."""
        import asyncio

        if approvals is not None:
            from .approvals import DENIED, NEEDS_GATE
            from .tools import _resolve_gate

            command = f'git merge codingdude/{name}'
            decision = approvals.decide(command)
            if decision in (NEEDS_GATE, DENIED):
                await _resolve_gate(approvals, command, always=decision == DENIED)
        proc = await asyncio.create_subprocess_exec(
            'git', 'merge', f'codingdude/{name}', '--no-edit',
            cwd=workdir, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=scrubbed_env(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        except TimeoutError:
            proc.kill()
            return 'merge timed out'
        out = (stdout.decode(errors='replace') + stderr.decode(errors='replace')).strip()
        code = proc.returncode if proc.returncode is not None else -1
        summary = f'exit {code}\n{out}' if out else f'exit {code}'
        return summary

    return FunctionToolset([
        worktree_create, worktree_merge, worktree_list, worktree_remove])
