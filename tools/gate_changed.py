# CodingDude - a personal coding agent.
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
"""The cheap local gate: the covering tests of the files this tree changed.

`gates.bat` with no arguments runs ruff, mypy, then this file. It asks the
#496 covering check which test files cover the changed paths (the import
graph, never the whole suite) and runs only those. The full suite runs once in
CI; `gates.bat --full` is the explicit opt-in.

More than 5 covering test files run on `gate_pytest.workers()` workers, with
the same `Watchdog` plugin the full-suite run gets (#514); 5 or fewer run
serially in this process.
"""
from __future__ import annotations

import shutil
import subprocess  # nosec B404 - fixed git argv only, no shell
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(workdir: Path, *args: str) -> str:
    git = shutil.which('git') or 'git'
    proc = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        [git, *args], cwd=workdir, capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else ''


def _branch_base(workdir: Path) -> str:
    """The merge-base with origin/main (or main), or '' when unavailable."""
    for ref in ('origin/main', 'main'):
        base = _git(workdir, 'merge-base', ref, 'HEAD').strip()
        if base:
            return base
    return ''


def changed_files(workdir: Path) -> list[str]:
    """Repo-relative paths changed in this tree or on this branch.

    Union of the working-tree changes against HEAD (staged, unstaged and
    untracked) and the branch changes against its base (`origin/main`, else
    `main`), so the gate still checks the branch after it is committed.
    Deleted paths are dropped: there is no file left for the import graph to
    resolve.
    """
    names: list[str] = []
    tracked = _git(workdir, 'diff', '--name-only', '-z', 'HEAD')
    untracked = _git(workdir, 'ls-files', '--others', '--exclude-standard', '-z')
    names.extend(n for n in tracked.split('\0') if n)
    names.extend(n for n in untracked.split('\0') if n)
    base = _branch_base(workdir)
    if base:
        on_branch = _git(workdir, 'diff', '--name-only', '-z', base, 'HEAD')
        names.extend(n for n in on_branch.split('\0') if n)
    seen: set[str] = set()
    out: list[str] = []
    for rel in names:
        posix = Path(rel).as_posix()
        if posix in seen or not (workdir / posix).is_file():
            continue
        seen.add(posix)
        out.append(posix)
    return sorted(out)


def related_tests(workdir: Path, changed: Sequence[str]) -> list[str]:
    """The covering test files for `changed`, via the #496 check."""
    if not changed:
        return []
    sys.path.insert(0, str(ROOT))
    from codingdude.covering import covering_tests

    return covering_tests(workdir, list(changed))


def _run_js(workdir: Path, rel: str) -> int:
    """One JS/TS test file, with the runner of the folder it belongs to."""
    from codingdude.covering import test_argv, test_folder

    folder = test_folder(workdir, rel)
    argv = test_argv(folder, (workdir / rel).relative_to(folder).as_posix())
    return subprocess.run(argv, cwd=folder).returncode  # nosec B603 - fixed argv


def run(workdir: Path | None = None, pytest_main=None) -> int:
    workdir = Path(workdir or ROOT)
    changed = changed_files(workdir)
    if not changed:
        print('[gates] no changed files - nothing to run')
        return 0
    print(f'[gates] changed: {", ".join(changed)}')
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "tools"))
    import gate_pytest

    from codingdude.covering import covering_tests, covering_tests_within

    tests = covering_tests_within(workdir, changed, 1)
    if not tests:
        print('[gates] no covering tests for the changed files')
        return 0
    transitive = covering_tests(workdir, changed)
    if len(transitive) > len(tests):
        print(f'[gates] {len(transitive) - len(tests)} covering test file(s) left for CI')
    print(f'[gates] pytest {len(tests)} covering test file(s) ...')
    js = [t for t in tests if not t.endswith('.py')]
    tests = [t for t in tests if t.endswith('.py')]
    for rel in js:
        # #507: pytest answers "not found" to a .ts file and runs nothing.
        code = _run_js(workdir, rel)
        if code:
            return code
    if not tests:
        return 0
    argv = ['-q']
    workers_run = len(tests) > 5
    if workers_run:
        argv += ['-n', gate_pytest.workers()]
    argv += tests
    if pytest_main is None:
        import pytest

        pytest_main = pytest.main
    if workers_run:
        # #514: the same watchdog the full-suite run arms - a workers run can
        # leave live threads behind just as the whole suite can.
        return int(pytest_main(
            argv, plugins=[gate_pytest.Watchdog(gate_pytest.linger_seconds())]))
    return int(pytest_main(argv))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    workdir = Path(args[0]) if args else ROOT
    return run(workdir)


if __name__ == '__main__':
    raise SystemExit(main())
