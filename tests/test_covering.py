# CodingDude ? a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or (at
# your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
# or FITNESS FOR A PARTICULAR PURPOSE. See the GNU Affero General Public
# License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
"""R13: covering-test selection and the per-edit covering report.

Seam: `codingdude.covering` picks the test files that cover a changed file
(direct, name-matched, and transitively via importers), runs only those
through `run_captured`, and renders the outcome; the tool wrapper appends that
report to an `edited ` / `wrote ` tool result, and `render_verdict` carries the
same covering block on an apply verdict. Everything here stubs `run_captured`:
no subprocess, no network, deterministic.
"""

import asyncio
from pathlib import Path

import pytest
from pydantic_ai.toolsets import FunctionToolset

from codingdude import covering
from codingdude.apply import ApplyVerdict, render_verdict

# Bound off the package, not `from codingdude.covering import`: the module is
# first-party once it exists and unknown (third-party to isort) before.
COVER_TIMEOUT_SECONDS = covering.COVER_TIMEOUT_SECONDS
CoveringToolset = covering.CoveringToolset
cover_files = covering.cover_files
covering_tests = covering.covering_tests
covering_toolset = covering.covering_toolset

ALPHA_SOURCE = 'def add(a, b):\n    return a + b\n'
ALPHA_TEST = (
    'from alpha import add\n'
    '\n'
    '\n'
    'def test_add():\n'
    '    assert add(1, 2) == 3\n'
)
RED_STDOUT = 'FAILED tests/test_alpha.py::test_add - assert 3 == 4\n'


class _Captured:
    """Stand-in for `codingdude.tools.Captured` with the three fields read."""

    def __init__(self, code: int, stdout: str = '', stderr: str = '') -> None:
        self.code = code
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture(autouse=True)
def _clean_memo():
    """The memo is session-global: every test starts from an empty one."""
    covering.reset_memo()
    yield
    covering.reset_memo()


def _run(coro):
    """Drive one coroutine to completion (no pytest-asyncio marks needed)."""
    return asyncio.run(coro)


def _seed(tmp_path: Path) -> Path:
    """A repo with `alpha.py` and the one test file that covers it."""
    workdir = tmp_path / 'repo'
    (workdir / 'tests').mkdir(parents=True)
    (workdir / 'alpha.py').write_text(ALPHA_SOURCE, encoding='utf-8')
    (workdir / 'tests' / 'test_alpha.py').write_text(
        ALPHA_TEST, encoding='utf-8')
    return workdir


def _fake_runner(monkeypatch, result=None, calls=None):
    """Replace `codingdude.covering.run_captured`; records every argv."""
    calls = calls if calls is not None else []

    async def fake_run_captured(argv, **_kwargs):
        calls.append([str(arg) for arg in argv])
        return result

    monkeypatch.setattr(covering, 'run_captured', fake_run_captured)
    return calls


def _is_whole_suite(argv: list[str]) -> bool:
    joined = ' '.join(argv)
    return 'pytest' in joined and 'tests/test_' not in joined


# --- selection: direct, name-matched, and transitive importers --------------


def test_covering_tests_finds_the_test_for_a_changed_module(tmp_path):
    workdir = _seed(tmp_path)
    assert covering_tests(workdir, ['alpha.py']) == ['tests/test_alpha.py']


def test_covering_tests_includes_tests_of_transitive_importers(tmp_path):
    workdir = _seed(tmp_path)
    (workdir / 'beta.py').write_text(
        'import alpha\n'
        '\n'
        '\n'
        'def total():\n'
        '    return alpha.add(1, 1)\n',
        encoding='utf-8',
    )
    (workdir / 'tests' / 'test_beta.py').write_text(
        'import beta\n'
        '\n'
        '\n'
        'def test_total():\n'
        '    assert beta.total() == 2\n',
        encoding='utf-8',
    )

    found = covering_tests(workdir, ['alpha.py'])
    assert 'tests/test_alpha.py' in found
    assert 'tests/test_beta.py' in found
    assert found == sorted(found)


# --- the run: one command, only the covering test file ----------------------


def test_cover_files_runs_only_the_covering_test_file(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    calls = _fake_runner(monkeypatch, _Captured(code=0, stdout='1 passed'))

    report = _run(cover_files(workdir, ['alpha.py']))

    assert len(calls) == 1
    assert 'tests/test_alpha.py' in ' '.join(calls[0])
    assert not any(_is_whole_suite(cmd) for cmd in calls)
    assert report.ran is True
    assert report.reason == 'ran'
    assert report.exit_code == 0
    assert 'tests/test_alpha.py' in report.render()


def test_a_file_with_no_covering_tests_runs_nothing(tmp_path, monkeypatch):
    workdir = tmp_path / 'repo'
    workdir.mkdir()
    (workdir / 'lonely.py').write_text('SOLO = 1\n', encoding='utf-8')
    calls = _fake_runner(monkeypatch, _Captured(code=0))

    report = _run(cover_files(workdir, ['lonely.py']))

    assert report.reason == 'no-covering-tests'
    assert report.ran is False
    assert calls == []


def test_a_red_covering_run_reports_the_failing_node_id(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    _fake_runner(monkeypatch, _Captured(code=1, stdout=RED_STDOUT))

    report = _run(cover_files(workdir, ['alpha.py']))

    assert report.exit_code == 1
    assert report.failing == ('tests/test_alpha.py::test_add',)
    assert 'tests/test_alpha.py::test_add' in report.render()


def test_a_timed_out_run_is_reported_as_timeout(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    _fake_runner(monkeypatch, None)

    report = _run(cover_files(workdir, ['alpha.py']))

    assert report.reason == 'timeout'


# --- the session memo: same tree skips, an edit reruns ----------------------


def test_the_session_memo_skips_the_same_tree_and_reruns_after_an_edit(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    calls = _fake_runner(monkeypatch, _Captured(code=0, stdout='1 passed'))

    first = _run(cover_files(workdir, ['alpha.py']))
    second = _run(cover_files(workdir, ['alpha.py']))
    assert first.reason == 'ran'
    assert second.reason == 'memo'
    assert len(calls) == 1

    (workdir / 'alpha.py').write_text(
        ALPHA_SOURCE + '\n\ndef mul(a, b):\n    return a * b\n',
        encoding='utf-8',
    )
    third = _run(cover_files(workdir, ['alpha.py']))
    assert third.reason == 'ran'
    assert len(calls) == 2


# --- the seam: the wrapper appends the report to an `edited ` result -------


def _ctx():
    """Minimal RunContext for tool enumeration (copied from the operator
    files seam test: plain function schemas ignore it; get_tools needs the
    max_retries/_tool_name_path defaults)."""
    from pydantic_ai._run_context import RunContext
    from pydantic_ai.usage import RunUsage

    return RunContext(
        deps=None, model=None, usage=RunUsage(), messages=[], tracer=None,
        retries={}, workspace=None,
    )


async def _call(wrapped, name: str, **args):
    """Drive one tool call through the wrapper with the real ToolsetTool."""
    ctx = _ctx()
    tools = await wrapped.get_tools(ctx)
    tool = tools.get(name)
    assert tool is not None, f'tool {name!r} not found in toolset'
    return await wrapped.call_tool(name, args, ctx=ctx, tool=tool)


def _edited_toolset():
    def edit_file(path: str) -> str:
        return f'edited {path}'

    return FunctionToolset([edit_file])


def test_the_covering_seam_appends_the_report_to_an_edited_result(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    _fake_runner(monkeypatch, _Captured(code=0, stdout='1 passed'))

    wrapped = covering_toolset([_edited_toolset()], workdir)
    assert isinstance(wrapped, CoveringToolset)
    result = _run(_call(wrapped, 'edit_file', path='alpha.py'))

    assert 'edited alpha.py' in result
    assert 'tests/test_alpha.py' in result


def test_the_covering_seam_surfaces_a_failing_node_id(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    _fake_runner(monkeypatch, _Captured(code=1, stdout=RED_STDOUT))

    wrapped = covering_toolset([_edited_toolset()], workdir)
    result = _run(_call(wrapped, 'edit_file', path='alpha.py'))

    assert 'edited alpha.py' in result
    assert 'tests/test_alpha.py::test_add' in result


# --- the verdict: the covering block renders, and the timeout is bounded ---


def test_the_covering_block_renders_in_the_apply_verdict(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    _fake_runner(monkeypatch, _Captured(code=1, stdout=RED_STDOUT))
    report = _run(cover_files(workdir, ['alpha.py']))

    verdict = ApplyVerdict(
        delegation_id='dlg-1',
        status='refused',
        reason='red-gate',
        detail='the covering tests are red',
        diff_key='diff-key',
        covering=report,
    )
    text = render_verdict(verdict)

    assert 'tests/test_alpha.py' in text
    assert 'tests/test_alpha.py::test_add' in text


def test_the_cover_timeout_stays_inside_a_session_budget():
    assert isinstance(COVER_TIMEOUT_SECONDS, int)
    assert 0 < COVER_TIMEOUT_SECONDS < 900
