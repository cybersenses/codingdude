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

After a group of edits, this finds the test files that cover the changed files
(via the import graph from ``build_module_graph``) and runs the nearest of them
inside a wall-clock budget, remembering what each file cost last time. Never
falls back to the whole suite: a change with no covering test reports
``no test covers`` and runs nothing.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import shutil
import statistics
import sys
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, WrapperToolset

from codingdude.callgraph import import_targets_of, module_names

from .repo_map import source_files
from .tools import run_captured, scrubbed_env

#: The wall-clock budget for one covering check (#496), the default of
#: `Config.covering.budget_seconds`. A budget in seconds, not a file count.
COVER_BUDGET_SECONDS: int = 30
#: What a test file with no remembered duration is assumed to cost.
ASSUMED_TEST_SECONDS: float = 6.0
#: The hard cap on one test file's run, whatever budget is left.
COVER_TIMEOUT_SECONDS: int = 120

#: The clock the budget is measured with; a seam the tests can drive.
_now = time.perf_counter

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


def _cache_key(workdir: Path) -> str:
    """A stable id for one workdir: the normcased path, hashed (#496)."""
    return hashlib.sha256(
        os.path.normcase(str(workdir)).encode('utf-8')).hexdigest()[:16]


def _cache_root() -> Path:
    base = (os.environ.get('LOCALAPPDATA') or os.environ.get('XDG_CACHE_HOME')
            or str(Path.home() / '.cache'))
    return Path(base) / 'codingdude'


def _seconds_file(workdir: Path) -> Path:
    """Where the per-test-file durations of `workdir` are kept (#496)."""
    return _cache_root() / 'cover-times' / f'{_cache_key(workdir)}.json'


def load_seconds(workdir: Path) -> dict[str, float]:
    """What each covering test file took last time, in seconds.

    A junk or missing file answers an empty map: a stale timing is an estimate,
    never a reason for the check to fail.
    """
    path = _seconds_file(workdir)
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    seconds = raw.get('seconds') if isinstance(raw, dict) else None
    if not isinstance(seconds, dict):
        return {}
    out: dict[str, float] = {}
    for name, value in seconds.items():
        if (isinstance(name, str) and isinstance(value, (int, float))
                and not isinstance(value, bool) and value >= 0):
            out[name] = float(value)
    return out


def remember_seconds(workdir: Path, rel: str, elapsed: float) -> None:
    """Record what one covering test file took, next to the earlier ones."""
    seconds = load_seconds(workdir)
    seconds[rel] = round(max(0.0, elapsed), 3)
    path = _seconds_file(workdir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'seconds': seconds}), encoding='utf-8')
    except OSError as exc:
        log.debug('covering timings: cannot write %s (%s)', path, exc)


def choose_tests(
    ordered: Sequence[str], seconds: Mapping[str, float], budget_seconds: float,
) -> tuple[list[str], list[str]]:
    """The nearest covering files that fit `budget_seconds`, and the rest (#496).

    `ordered` is nearest-first; a file with no remembered duration is estimated
    as the median of the known ones, or `ASSUMED_TEST_SECONDS` when none is
    known. The nearest file is always taken, however long it is remembered to
    take: a check that runs nothing says nothing.
    """
    if not ordered:
        return [], []
    known = [float(v) for v in seconds.values()]
    assumed = statistics.median(known) if known else ASSUMED_TEST_SECONDS
    run_now = [ordered[0]]
    spent = float(seconds.get(ordered[0], assumed))
    for rel in ordered[1:]:
        estimate = float(seconds.get(rel, assumed))
        if spent + estimate > budget_seconds:
            break
        run_now.append(rel)
        spent += estimate
    taken = set(run_now)
    return run_now, [rel for rel in ordered if rel not in taken]


def _map_cache_file(workdir: Path) -> Path:
    """Where the kept map for `workdir` lives between sessions."""
    return _cache_root() / 'cover-map' / f'{_cache_key(workdir)}.json'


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


def covering_tests_within(
    workdir: Path, changed: Sequence[str], max_hops: int = 1,
) -> list[str]:
    """Sorted runnable test paths within `max_hops` hops of `changed`."""
    return sorted(
        rel for rel, hops in _covering_by_distance(workdir, changed).items()
        if hops <= max_hops
    )


def covering_order(workdir: Path, changed: Sequence[str]) -> list[str]:
    """Covering tests nearest first: the changed file's own tests lead."""
    distances = _covering_by_distance(workdir, changed)
    return [
        rel for rel, _hops in sorted(
            distances.items(), key=lambda item: (item[1], item[0]))
    ]


CoverReason = Literal[
    'passed', 'passed-so-far', 'failed', 'no-test-finished',
    'no-covering-tests', 'error']


def _reason_for(
    failing: Sequence[str], left: Sequence[str], ran: Sequence[str] = (),
) -> CoverReason:
    """The one place the reason of a finished check is decided.

    `ran` is what actually finished: with nothing finished there is nothing to
    call passed, however many files the budget still had left (#502).
    """
    if failing:
        return 'failed'
    if left:
        return 'passed-so-far' if ran else 'no-test-finished'
    return 'passed'


@dataclass(frozen=True)
class CoverReport:
    """What covering tests ran (or didn't) for a set of changed files."""

    ran: bool
    reason: CoverReason
    tests: tuple[str, ...] = ()
    command: str = ''
    exit_code: int = 0
    failing: tuple[str, ...] = ()
    summary: str = ''
    left_for_full_run: tuple[str, ...] = ()
    #: The same tree was already checked: the report is that answer repeated,
    #: not a new run (`covering tests: ... - unchanged since the last check`).
    cached: bool = False

    def _header(self) -> str:
        if self.reason == 'passed-so-far':
            head = (f'covering tests: passed so far, '
                    f'{len(self.left_for_full_run)} files left for the full run')
        elif self.reason == 'no-test-finished':
            head = ('covering tests: no test file finished inside the budget, '
                    f'{len(self.left_for_full_run)} covering test files '
                    'were not run')
        elif self.reason == 'passed':
            head = f'covering tests: passed ({len(self.tests)} files)'
        elif self.reason == 'failed':
            head = 'covering tests: failed'
        else:
            head = f'covering tests ({self.reason}):'
        if self.cached:
            return f'{head} - unchanged since the last check, not re-run'
        return head

    def render(self) -> str:
        if self.reason == 'no-covering-tests':
            return self.summary
        lines = [self._header()]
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
    workdir: Path, changed: Sequence[str], tests: Sequence[str],
    budget_seconds: float = COVER_BUDGET_SECONDS,
) -> tuple:
    changed_items = tuple(
        (Path(p).as_posix(), *_mtime_size(workdir / p)) for p in changed
    )
    test_items = tuple(
        (t, *_mtime_size(workdir / t)) for t in tests
    )
    return (
        Path(workdir).as_posix(),
        (float(budget_seconds),),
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
    return dataclasses.replace(report, ran=False, cached=True)


def _venv_bin(workdir: Path) -> Path:
    """The workdir's `.venv` script directory (`Scripts` on Windows)."""
    return Path(workdir) / '.venv' / ('Scripts' if os.name == 'nt' else 'bin')


def covering_env(workdir: Path) -> dict:
    """Scrubbed env with the workdir's .venv prepended to PATH."""
    env = scrubbed_env()
    sub = _venv_bin(workdir)
    if sub.is_dir():
        key = next((k for k in env if k.lower() == 'path'), 'PATH')
        env[key] = f'{sub}{os.pathsep}{env.get(key, "")}'
    return env


_FAIL_RE = re.compile(r'^(?:FAILED|ERROR) (\S+)')
#: vitest / jest name a failing test file as `FAIL  src/x.test.ts` or prefix the
#: failing case with a cross.
_JS_FAIL_RE = re.compile(r'^\s*(?:FAIL|[×✕])\s+(\S+)')


def _parse_failing(stdout: str, stderr: str) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for stream in (stdout, stderr):
        for line in stream.splitlines():
            m = _FAIL_RE.match(line) or _JS_FAIL_RE.match(line)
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
    sub = _venv_bin(workdir)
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


def _js_runner(workdir: Path) -> str:
    """Which JS/TS runner the repo declares: `jest` or `vitest` (#502)."""
    try:
        pkg = json.loads((Path(workdir) / 'package.json').read_text(
            encoding='utf-8'))
    except (OSError, ValueError):
        return 'vitest'
    if not isinstance(pkg, dict):
        return 'vitest'
    deps: dict = {}
    for key in ('dependencies', 'devDependencies'):
        section = pkg.get(key)
        if isinstance(section, dict):
            deps.update(section)
    if 'jest' in deps and 'vitest' not in deps:
        return 'jest'
    return 'vitest'


def js_test_argv(workdir: Path, tests: Sequence[str]) -> list[str]:
    """The repo's own JS/TS runner for `tests` — never pytest (#502).

    `npx` is resolved to its real path: on Windows it is `npx.cmd`, which
    `create_subprocess_exec` cannot start by the bare name.
    """
    npx = shutil.which('npx') or 'npx'
    if _js_runner(workdir) == 'jest':
        return [npx, '--no-install', 'jest', *tests]
    return [npx, '--no-install', 'vitest', 'run', *tests]


def test_argv(workdir: Path, rel: str) -> list[str]:
    """The command that runs one covering test file: pytest for Python, the
    repo's own JS/TS runner for a `.test.ts` / `.spec.js` file (#502)."""
    if Path(rel).suffix in _JS_TS_EXTS:
        return js_test_argv(workdir, [rel])
    return pytest_argv(workdir, [rel])


def test_folder(workdir: Path, rel: str) -> Path:
    """Where the command for one test file runs.

    A JS/TS test runs in the nearest folder above it with a `package.json`: in a
    project with its screen in `frontend/`, the root has no runner at all (#507).
    """
    root = Path(workdir)
    if Path(rel).suffix in _JS_TS_EXTS:
        for parent in Path(rel).parents:
            if (root / parent / 'package.json').is_file():
                return root / parent
    return root


async def cover_files(
    workdir: Path, changed: Sequence[str],
    budget_seconds: float = COVER_BUDGET_SECONDS,
) -> CoverReport:
    """Find and run the covering tests for `changed`, inside `budget_seconds`.

    Never raises: the result rides on a tool call the agent is waiting for, so
    a failure here must come back as a report, not as an exception.
    """
    try:
        return await _cover_files(workdir, changed, budget_seconds)
    except Exception as exc:  # noqa: BLE001 - the seam is a tool result
        log.warning('covering check for %s failed: %s', list(changed), exc)
        return CoverReport(
            False, 'error',
            summary=f'covering check failed: {type(exc).__name__}: {exc}',
        )


async def _cover_files(
    workdir: Path, changed: Sequence[str],
    budget_seconds: float = COVER_BUDGET_SECONDS,
) -> CoverReport:
    workdir = Path(workdir)
    # The budget is charged from the first thing the check does: building the
    # module map is part of what the check costs, not a free step before it.
    deadline = _now() + budget_seconds
    ordered = covering_order(workdir, changed)
    if not ordered:
        return CoverReport(
            False, 'no-covering-tests',
            summary='no test covers ' + ', '.join(changed),
        )

    key = _memo_key(workdir, changed, ordered, budget_seconds)
    hit = _memo_get(key)
    if hit is not None:
        return hit

    # What the map build took is already spent: the files chosen must fit the
    # rest. The nearest one is taken whatever is left, so the check still runs.
    run_now, _left = choose_tests(
        ordered, load_seconds(workdir), max(0.0, deadline - _now()))
    ran: list[str] = []
    failing: tuple[str, ...] = ()
    summary = ''
    command = ''
    exit_code = 0
    for rel in run_now:
        if ran and deadline - _now() <= 0:
            break
        folder = test_folder(workdir, rel)
        argv = test_argv(folder, (workdir / rel).relative_to(folder).as_posix())
        command = ' '.join(argv)
        started = _now()
        # The budget is the clock, not a file count: every file gets only what
        # is left of it, the nearest one included, so "the time is up" stops
        # the check instead of one file running to the hard cap.
        allowed = min(float(COVER_TIMEOUT_SECONDS), deadline - started)
        captured = await run_captured(
            argv, cwd=folder, timeout=int(max(1.0, math.ceil(allowed))),
            env=covering_env(workdir),
        )
        remember_seconds(workdir, rel, _now() - started)
        if captured is None:
            break
        ran.append(rel)
        exit_code = captured.code
        summary = _summary(captured.stdout, captured.stderr)
        if captured.code != 0:
            failing = _parse_failing(captured.stdout, captured.stderr) or (rel,)
            break
    done = set(ran)
    left = tuple(rel for rel in ordered if rel not in done)
    report = CoverReport(
        True, _reason_for(failing, left, ran),
        tests=tuple(ran),
        command=command,
        exit_code=exit_code,
        failing=failing,
        summary=summary,
        left_for_full_run=left,
    )
    _memo_store(key, report)
    return report


@dataclass
class CoveringToolset(WrapperToolset):
    """Wrap an edit toolset and check covering tests once per group of edits.

    An edit is only recorded, never checked: the check runs when the agent
    moves on from editing (its next non-edit tool call) or when the run ends
    (`flush_covering`). Unchanged code is not tested again - the memo and the
    remembered per-file timings both key on size and mtime.

    A dataclass like `OperatorFilesToolset`: `dataclasses.replace` on the
    toolset tree rebuilds it by its own fields, and a hand-written
    `__init__` made that raise.
    """

    workdir: Path
    budget_seconds: float = COVER_BUDGET_SECONDS
    pending: set[str] = field(default_factory=set, compare=False, repr=False)

    async def call_tool(self, name, tool_args, ctx, tool):
        result = await super().call_tool(name, tool_args, ctx, tool)
        is_edit = (
            name in {'edit_file', 'edit_symbol', 'write_file'}
            and isinstance(result, str)
            and (result.startswith('edited ') or result.startswith('wrote '))
            and isinstance(tool_args.get('path'), str)
        )
        if is_edit:
            self.pending.add(tool_args['path'])
            return result
        report = await self.flush()
        if report is None or not isinstance(result, str):
            return result
        return result + '\n' + report.render()

    async def flush(self) -> CoverReport | None:
        """Run the covering tests for the whole pending group, once.

        Returns None when nothing was edited since the last flush, so an
        unchanged tree costs nothing.
        """
        if not self.pending:
            return None
        changed = sorted(self.pending)
        self.pending.clear()
        return await cover_files(
            self.workdir, changed, budget_seconds=self.budget_seconds)


def _iter_covering(toolsets: Any) -> Iterator[CoveringToolset]:
    """Every `CoveringToolset` in a (possibly wrapped, nested) toolset tree."""
    if isinstance(toolsets, CoveringToolset):
        yield toolsets
    elif isinstance(toolsets, (list, tuple)):
        for item in toolsets:
            yield from _iter_covering(item)
        return
    wrapped = getattr(toolsets, 'wrapped', None)
    if wrapped is not None:
        yield from _iter_covering(wrapped)
    inner = getattr(toolsets, 'toolsets', None)
    if inner is not None:
        yield from _iter_covering(inner)


async def flush_covering(toolsets: Any) -> CoverReport | None:
    """Flush every pending covering group in `toolsets` before a run is done.

    Pending edits at the end of a run are checked here, so a run that ends on
    an edit is never left unverified. Returns None when nothing was pending.
    """
    reports: list[CoverReport] = []
    for toolset in _iter_covering(toolsets):
        report = await toolset.flush()
        if report is not None:
            reports.append(report)
    return _merge_reports(reports)


def _merge_reports(reports: Sequence[CoverReport]) -> CoverReport | None:
    """One report for several flushed groups: the failing one leads."""
    if not reports:
        return None
    if len(reports) == 1:
        return reports[0]
    tests = tuple(t for r in reports for t in r.tests)
    failing = tuple(n for r in reports for n in r.failing)
    left = tuple(t for r in reports for t in r.left_for_full_run)
    return CoverReport(
        True, _reason_for(failing, left, tests),
        tests=tests,
        command=reports[-1].command,
        exit_code=next((r.exit_code for r in reports if r.exit_code), 0),
        failing=failing,
        summary='; '.join(r.summary for r in reports if r.summary),
        left_for_full_run=left,
    )


def covering_toolset(
    toolsets: AbstractToolset[Any] | list[AbstractToolset[Any]],
    workdir: Path,
    budget_seconds: float = COVER_BUDGET_SECONDS,
) -> CoveringToolset:
    """Wrap a single AbstractToolset or a list into CombinedToolset."""
    if isinstance(toolsets, AbstractToolset):
        return CoveringToolset(
            wrapped=toolsets, workdir=workdir, budget_seconds=budget_seconds)
    return CoveringToolset(
        wrapped=CombinedToolset(list(toolsets)), workdir=workdir,
        budget_seconds=budget_seconds,
    )
