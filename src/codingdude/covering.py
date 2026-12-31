# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or (at
# your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
# or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Covering tests for a file the agent edited (ticket #496).

After an edit, this finds the test files that cover the changed files
(via the import graph from ``build_module_graph``) and runs them. Never
falls back to the whole suite: a change with no covering test reports
``no test covers`` and runs nothing.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import shutil
import sys
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, WrapperToolset

from codingdude.callgraph import import_targets_of, module_names

from .repo_map import source_files
from .tools import run_captured, scrubbed_env

COVER_TIMEOUT_SECONDS: int = 120
#: The nearest covering tests run now; the rest are named for the full run.
COVER_MAX_TEST_FILES: int = 10

log = logging.getLogger(__name__)

_TEST_PARTS = {'tests', 'test', '__tests__'}
_JS_TS_EXTS = {'.js', '.jsx', '.mjs', '.ts', '.tsx'}
_TEST_NAME_RE = re.compile(r'^(?:test_.+|.+_test)\.py$')
_JS_TEST_RE = re.compile(r'.+\.(?:test|spec)\.[cm]?[jt]sx?$')
_HELPER_NAMES = {'conftest.py', '__init__.py'}
_MEMO_CAP = 64

_MEMO: dict[tuple, CoverReport] = {}
_MEMO_ORDER: deque[tuple] = deque()
_MAP_CACHE: dict[str, dict[str, list]] = {}


def is_test_file(rel: str) -> bool:
    """Is this repo-relative path a test file?"""
    p = Path(rel)
    if any(part in _TEST_PARTS for part in p.parts):
        return True
    name = p.name
    stem = p.stem
    if stem.startswith('test_'):
        return True
    if name.endswith('_test.py'):
        return True
    suffix = p.suffix
    if suffix in _JS_TS_EXTS:
        for marker in ('.test.', '.spec.'):
            idx = name.find(marker)
            if idx != -1 and name[idx + len(marker):] == suffix[1:]:
                # marker before the extension: 'foo.test.ts' / 'foo.spec.js'
                return True
    return False


def is_runnable_test(rel: str) -> bool:
    """Would pytest (or vitest) be pointed at this path as a test file?

    `tests/conftest.py` and `tests/fleet.py` sit under a test directory but are
    helpers: named to pytest they collect nothing.
    """
    name = Path(rel).name
    if name in _HELPER_NAMES:
        return False
    if name.endswith('.py'):
        return bool(_TEST_NAME_RE.match(name))
    return bool(_JS_TEST_RE.match(name))


def _map_cache_file(workdir: Path) -> Path:
    """Where the kept map for `workdir` lives between sessions."""
    base = (os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_CACHE_HOME')
            or str(Path.home() / '.cache'))
    key = hashlib.sha256(
        os.path.normcase(str(workdir)).encode('utf-8')).hexdigest()[:16]
    return Path(base) / 'codingdude' / 'cover-map' / f'{key}.json'


def _tree_digest(files: list[Path], root: Path) -> str:
    """A digest of which files exist: an import target list is only valid
    against the tree it was resolved in (#496)."""
    listing = '\n'.join(f.relative_to(root).as_posix() for f in files)
    return hashlib.sha256(listing.encode('utf-8')).hexdigest()[:16]


def _valid_entry(entry: object) -> bool:
    return (
        isinstance(entry, list) and len(entry) == 3
        and isinstance(entry[0], int) and isinstance(entry[1], int)
        and isinstance(entry[2], list)
        and all(isinstance(t, str) for t in entry[2])
    )


def _load_entries(workdir: Path, tree: str) -> dict[str, list]:
    """The kept map: repo-relative path -> [size, mtime_ns, import targets]."""
    key = f'{workdir}|{tree}'
    cached = _MAP_CACHE.get(key)
    if cached is not None:
        return cached
    entries: dict[str, list] = {}
    path = _map_cache_file(workdir)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if (
            isinstance(data, dict)
            and data.get('tree') == tree
            and os.path.normcase(str(data.get('workdir'))) == os.path.normcase(
                str(workdir))
            and isinstance(data.get('files'), dict)
        ):
            entries = {
                rel: entry for rel, entry in data['files'].items()
                if _valid_entry(entry)
            }
    except (OSError, ValueError) as exc:
        log.debug('covering map: no usable kept map at %s (%s)', path, exc)
    _MAP_CACHE[key] = entries
    return entries


def _save_entries(workdir: Path, tree: str, entries: dict[str, list]) -> None:
    _MAP_CACHE[f'{workdir}|{tree}'] = entries
    path = _map_cache_file(workdir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {'workdir': str(workdir), 'tree': tree, 'files': entries}),
            encoding='utf-8',
        )
    except OSError as exc:
        log.debug('covering map: cannot keep the map at %s (%s)', path, exc)


def module_map(workdir: Path) -> dict[str, list[str]]:
    """Repo-relative path -> the files it imports, kept and updated in place.

    The walk is cheap (a stat per file); only a file whose size or mtime moved
    is parsed again, so an edit re-reads one file instead of the whole tree.
    The tree digest guards the entries' meaning: adding or deleting a file
    changes what an unchanged import resolves to, so it re-parses everything.
    """
    workdir = Path(workdir).resolve()
    files = source_files(workdir, 1000)
    by_module = module_names(files, workdir)
    tree = _tree_digest(files, workdir)
    entries = _load_entries(workdir, tree)
    fresh: dict[str, list] = {}
    dirty = len(entries) != len(files)
    for f in files:
        rel = f.relative_to(workdir).as_posix()
        size, mtime = _mtime_size(f)
        entry = entries.get(rel)
        if entry and entry[0] == size and entry[1] == mtime:
            fresh[rel] = entry
            continue
        targets = sorted(
            t for t in import_targets_of(f, workdir, files, by_module)
            if t != rel
        )
        fresh[rel] = [size, mtime, targets]
        dirty = True
    if dirty:
        _save_entries(workdir, tree, fresh)
    return {rel: entry[2] for rel, entry in fresh.items()}


def _covering_by_distance(
    workdir: Path, changed: Sequence[str],
) -> dict[str, int]:
    """Covering test path -> hops from the changed file (0 = changed itself)."""
    workdir = Path(workdir).resolve()
    changed_posix = [Path(p).as_posix() for p in changed]
    reverse: dict[str, set[str]] = {}
    for importer, targets in module_map(workdir).items():
        for target in targets:
            reverse.setdefault(target, set()).add(importer)

    distance: dict[str, int] = {}
    frontier: deque[tuple[str, int]] = deque(
        (rel, 0) for rel in changed_posix)
    while frontier:
        cur, hops = frontier.popleft()
        if cur in distance:
            continue
        distance[cur] = hops
        for importer in reverse.get(cur, ()):
            if importer not in distance:
                frontier.append((importer, hops + 1))

    return {
        rel: hops for rel, hops in distance.items()
        if is_test_file(rel) and is_runnable_test(rel)
    }


def covering_tests(workdir: Path, changed: Sequence[str]) -> list[str]:
    """Sorted, deduped repo-relative test paths covering `changed` files."""
    return sorted(_covering_by_distance(workdir, changed))


def covering_order(workdir: Path, changed: Sequence[str]) -> list[str]:
    """Covering tests nearest first: the changed file's own tests lead."""
    distances = _covering_by_distance(workdir, changed)
    return [
        rel for rel, _hops in sorted(
            distances.items(), key=lambda item: (item[1], item[0]))
    ]


@dataclass(frozen=True)
class CoverReport:
    """What covering tests ran (or didn't) for a set of changed files."""

    ran: bool
    reason: str
    tests: tuple[str, ...] = ()
    command: str = ''
    exit_code: int = 0
    failing: tuple[str, ...] = ()
    summary: str = ''
    left_for_full_run: tuple[str, ...] = ()

    def render(self) -> str:
        lines = []
        if self.reason == 'no-covering-tests':
            lines.append(self.summary)
        else:
            lines.append(f'covering tests ({self.reason}):')
            for t in self.tests:
                lines.append(f'  {t}')
            if self.failing:
                lines.append('failing:')
                for node in self.failing:
                    lines.append(f'  {node}')
            if self.summary:
                lines.append(f'  {self.summary}')
            if self.left_for_full_run:
                lines.append(
                    f'left for the full run ({len(self.left_for_full_run)} '
                    'covering test files, not run now):')
                for t in self.left_for_full_run:
                    lines.append(f'  {t}')
        return '\n'.join(lines)


def _mtime_size(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_size, st.st_mtime_ns
    except OSError as exc:
        log.debug('covering memo: cannot stat %s (%s)', path, exc)
        return 0, 0


def _memo_key(
    workdir: Path, changed: Sequence[str], tests: list[str],
) -> tuple:
    changed_items = tuple(
        (Path(p).as_posix(), *_mtime_size(workdir / p)) for p in changed
    )
    test_items = tuple(
        (t, *_mtime_size(workdir / t)) for t in tests
    )
    return (
        Path(workdir).as_posix(),
        tuple(tests),
        changed_items,
        test_items,
    )


def reset_memo() -> None:
    """Clear the memo."""
    _MEMO.clear()
    _MEMO_ORDER.clear()


def _memo_store(key: tuple, report: CoverReport) -> None:
    _MEMO[key] = report
    _MEMO_ORDER.append(key)
    while len(_MEMO_ORDER) > _MEMO_CAP:
        oldest = _MEMO_ORDER.popleft()
        _MEMO.pop(oldest, None)


def _memo_get(key: tuple) -> CoverReport | None:
    report = _MEMO.get(key)
    if report is None:
        return None
    return dataclasses.replace(report, ran=False, reason='memo')


def covering_env(workdir: Path) -> dict:
    """Scrubbed env with the workdir's .venv prepended to PATH."""
    env = scrubbed_env()
    venv = Path(workdir) / '.venv'
    if venv.is_dir():
        sub = venv / ('Scripts' if os.name == 'nt' else 'bin')
        if sub.is_dir():
            key = next((k for k in env if k.lower() == 'path'), 'PATH')
            env[key] = f'{sub}{os.pathsep}{env.get(key, "")}'
    return env


_FAIL_RE = re.compile(r'^(?:FAILED|ERROR) (\S+)')


def _parse_failing(stdout: str, stderr: str) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for stream in (stdout, stderr):
        for line in stream.splitlines():
            m = _FAIL_RE.match(line)
            if m:
                node = m.group(1)
                if node not in seen:
                    seen.add(node)
                    out.append(node)
                if len(out) >= 5:
                    return tuple(out)
    return tuple(out)


def _summary(stdout: str, stderr: str) -> str:
    for stream in (stdout, stderr):
        lines = [ln.strip() for ln in stream.splitlines() if ln.strip()]
        if lines:
            return lines[-1][:200]
    return ''


def _venv_python(workdir: Path) -> str:
    """The workdir's own interpreter, or '' when it has no .venv."""
    sub = Path(workdir) / '.venv' / ('Scripts' if os.name == 'nt' else 'bin')
    for name in ('python.exe', 'python'):
        candidate = sub / name
        if candidate.is_file():
            return str(candidate)
    return ''


def pytest_argv(workdir: Path, tests: Sequence[str]) -> list[str]:
    """The targeted pytest command for `tests` in `workdir`.

    The workdir's own .venv interpreter when it has one (no `uv` start-up on
    every edit), `uv run pytest` when it declares a pyproject and uv exists,
    else this interpreter. Never a bare whole-suite run: `tests` is named file
    by file.
    """
    venv = _venv_python(workdir)
    if venv:
        return [venv, '-m', 'pytest', '-q', *tests]
    if (Path(workdir) / 'pyproject.toml').is_file() and shutil.which('uv'):
        return ['uv', 'run', 'pytest', '-q', *tests]
    return [sys.executable, '-m', 'pytest', '-q', *tests]


async def cover_files(workdir: Path, changed: Sequence[str]) -> CoverReport:
    """Find and run the tests covering `changed` files.

    Never raises: the result rides on a tool call the agent is waiting for, so
    a failure here must come back as a report, not as an exception.
    """
    try:
        return await _cover_files(workdir, changed)
    except Exception as exc:  # noqa: BLE001 - the seam is a tool result
        log.warning('covering check for %s failed: %s', list(changed), exc)
        return CoverReport(
            False, 'error',
            summary=f'covering check failed: {type(exc).__name__}: {exc}',
        )


async def _cover_files(workdir: Path, changed: Sequence[str]) -> CoverReport:
    workdir = Path(workdir)
    ordered = covering_order(workdir, changed)
    if not ordered:
        return CoverReport(
            False, 'no-covering-tests',
            summary='no test covers ' + ', '.join(changed),
        )
    tests = ordered[:COVER_MAX_TEST_FILES]
    left = tuple(ordered[COVER_MAX_TEST_FILES:])

    key = _memo_key(workdir, changed, ordered)
    hit = _memo_get(key)
    if hit is not None:
        return hit

    argv = pytest_argv(workdir, tests)
    captured = await run_captured(
        argv, cwd=workdir, timeout=COVER_TIMEOUT_SECONDS,
        env=covering_env(workdir),
    )
    if captured is None:
        report = CoverReport(
            True, 'timeout',
            tests=tuple(tests),
            command=' '.join(argv),
            exit_code=-1,
            summary=f'timed out after {COVER_TIMEOUT_SECONDS}s',
            left_for_full_run=left,
        )
    else:
        failing = _parse_failing(captured.stdout, captured.stderr)
        report = CoverReport(
            True, 'ran',
            tests=tuple(tests),
            command=' '.join(argv),
            exit_code=captured.code,
            failing=failing,
            summary=_summary(captured.stdout, captured.stderr),
            left_for_full_run=left,
        )
    _memo_store(key, report)
    return report


@dataclass
class CoveringToolset(WrapperToolset):
    """Wrap an edit toolset so edits run their covering tests.

    A dataclass like `OperatorFilesToolset`: `dataclasses.replace` on the
    toolset tree rebuilds it by its own fields, and a hand-written
    `__init__` made that raise.
    """

    workdir: Path

    async def call_tool(self, name, tool_args, ctx, tool):
        result = await super().call_tool(name, tool_args, ctx, tool)
        if (
            name in {'edit_file', 'edit_symbol', 'write_file'}
            and isinstance(result, str)
            and (result.startswith('edited ') or result.startswith('wrote '))
            and isinstance(tool_args.get('path'), str)
        ):
            report = await cover_files(self.workdir, [tool_args['path']])
            return result + '\n' + report.render()
        return result


def covering_toolset(
    toolsets: AbstractToolset[Any] | list[AbstractToolset[Any]],
    workdir: Path,
) -> CoveringToolset:
    """Wrap a single AbstractToolset or a list into CombinedToolset."""
    if isinstance(toolsets, AbstractToolset):
        return CoveringToolset(wrapped=toolsets, workdir=workdir)
    return CoveringToolset(
        wrapped=CombinedToolset(list(toolsets)), workdir=workdir,
    )
