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

from codingdude.callgraph import build_module_graph

from .tools import run_captured, scrubbed_env

COVER_TIMEOUT_SECONDS: int = 120

log = logging.getLogger(__name__)

_TEST_PARTS = {'tests', 'test', '__tests__'}
_JS_TS_EXTS = {'.js', '.jsx', '.mjs', '.ts', '.tsx'}
_MEMO_CAP = 64

_MEMO: dict[tuple, CoverReport] = {}
_MEMO_ORDER: deque[tuple] = deque()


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


def covering_tests(workdir: Path, changed: Sequence[str]) -> list[str]:
    """Sorted, deduped repo-relative test paths covering `changed` files."""
    # Absolute: build_module_graph resolves its files, and a relative root
    # makes the JS import scan raise while relativising them.
    workdir = Path(workdir).resolve()
    changed_posix = [Path(p).as_posix() for p in changed]
    graph = build_module_graph(workdir)
    edges = graph['edges']
    reverse: dict[str, set[str]] = {}
    for importer, imported in edges:
        reverse.setdefault(imported, set()).add(importer)

    reached: set[str] = set()
    frontier = list(changed_posix)
    while frontier:
        cur = frontier.pop()
        if cur in reached:
            continue
        reached.add(cur)
        for imp in reverse.get(cur, ()):
            if imp not in reached:
                frontier.append(imp)

    tests: set[str] = set()
    for rel in reached:
        if is_test_file(rel):
            tests.add(rel)
    for rel in changed_posix:
        if is_test_file(rel):
            tests.add(rel)
    return sorted(tests)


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

    `uv run pytest` only when the workdir declares a pyproject AND uv exists;
    otherwise the workdir's own .venv interpreter, then this interpreter.
    Never a bare whole-suite run: `tests` is named file by file.
    """
    if (Path(workdir) / 'pyproject.toml').is_file() and shutil.which('uv'):
        return ['uv', 'run', 'pytest', '-q', *tests]
    return [_venv_python(workdir) or sys.executable, '-m', 'pytest', '-q', *tests]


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
    tests = covering_tests(workdir, changed)
    if not tests:
        return CoverReport(
            False, 'no-covering-tests',
            summary='no test covers ' + ', '.join(changed),
        )

    key = _memo_key(workdir, changed, tests)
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
