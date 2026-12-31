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
import json
from pathlib import Path

import pytest
from pydantic_ai.toolsets import FunctionToolset

from codingdude import covering
from codingdude.apply import ApplyVerdict, render_verdict

# Bound off the package, not `from codingdude.covering import`: the module is
# first-party once it exists and unknown (third-party to isort) before.
COVER_BUDGET_SECONDS = covering.COVER_BUDGET_SECONDS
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
def _clean_memo(tmp_path, monkeypatch):
    """The memo is session-global and the map is kept on disk: every test
    starts from a clean one that cannot touch the real cache directory."""
    cache_dir = tmp_path / 'kept-maps'
    monkeypatch.setattr(
        covering, '_map_cache_file',
        lambda workdir: cache_dir / f'{Path(workdir).name}.json')
    covering.reset_memo()
    covering._MAP_CACHE.clear()
    yield
    covering.reset_memo()
    covering._MAP_CACHE.clear()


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


def _fake_runner(monkeypatch, result=None, calls=None, kwargs_seen=None):
    """Replace `codingdude.covering.run_captured`; records every argv."""
    calls = calls if calls is not None else []

    async def fake_run_captured(argv, **kwargs):
        calls.append([str(arg) for arg in argv])
        if kwargs_seen is not None:
            kwargs_seen.append(kwargs)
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
    assert report.reason == 'passed'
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


def test_a_run_killed_at_the_cap_is_left_not_called_timed_out(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    _fake_runner(monkeypatch, None)

    report = _run(cover_files(workdir, ['alpha.py']))

    assert report.reason != 'timeout'
    assert report.tests == ()
    assert 'tests/test_alpha.py' in report.left_for_full_run
    assert 'timed out' not in report.render()


# --- the session memo: same tree skips, an edit reruns ----------------------


def test_the_session_memo_skips_the_same_tree_and_reruns_after_an_edit(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    calls = _fake_runner(monkeypatch, _Captured(code=0, stdout='1 passed'))

    first = _run(cover_files(workdir, ['alpha.py']))
    second = _run(cover_files(workdir, ['alpha.py']))
    assert first.reason == 'passed'
    assert second.reason == 'passed' and second.cached
    assert 'unchanged since the last check, not re-run' in second.render()
    assert len(calls) == 1

    (workdir / 'alpha.py').write_text(
        ALPHA_SOURCE + '\n\ndef mul(a, b):\n    return a * b\n',
        encoding='utf-8',
    )
    third = _run(cover_files(workdir, ['alpha.py']))
    assert third.reason == 'passed'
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

    def read_file(path: str) -> str:
        return f'contents of {path}'

    return FunctionToolset([edit_file, read_file])


def test_the_covering_seam_appends_the_report_to_the_next_tool_call(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    calls = _fake_runner(monkeypatch, _Captured(code=0, stdout='1 passed'))

    wrapped = covering_toolset([_edited_toolset()], workdir)
    assert isinstance(wrapped, CoveringToolset)
    edited = _run(_call(wrapped, 'edit_file', path='alpha.py'))

    assert edited == 'edited alpha.py'  # the edit itself runs nothing
    assert calls == []

    result = _run(_call(wrapped, 'read_file', path='alpha.py'))

    assert 'contents of alpha.py' in result
    assert 'tests/test_alpha.py' in result


def test_the_covering_seam_surfaces_a_failing_node_id(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    _fake_runner(monkeypatch, _Captured(code=1, stdout=RED_STDOUT))

    wrapped = covering_toolset([_edited_toolset()], workdir)
    _run(_call(wrapped, 'edit_file', path='alpha.py'))
    result = _run(_call(wrapped, 'read_file', path='alpha.py'))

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


def test_the_covering_run_is_given_the_time_limit(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    seen: list[dict] = []
    _fake_runner(
        monkeypatch, _Captured(code=0, stdout='1 passed'), kwargs_seen=seen)

    _run(cover_files(workdir, ['alpha.py']))

    assert seen, 'run_captured was never called'
    # The budget is the clock (#496): the nearest file gets the budget, not
    # the hard cap, so "the time is up" really stops the check.
    assert seen[0]['timeout'] == COVER_BUDGET_SECONDS
    assert 0 < COVER_BUDGET_SECONDS <= COVER_TIMEOUT_SECONDS < 900


def test_the_targeted_command_uses_the_workdir_interpreter(
        tmp_path, monkeypatch):
    import os
    import sys

    workdir = tmp_path / 'repo'
    sub = workdir / '.venv' / ('Scripts' if os.name == 'nt' else 'bin')
    sub.mkdir(parents=True)
    interpreter = sub / ('python.exe' if os.name == 'nt' else 'python')
    interpreter.write_text('', encoding='utf-8')
    monkeypatch.setattr(covering.shutil, 'which', lambda _name: None)

    argv = covering.pytest_argv(workdir, ['tests/test_alpha.py'])

    assert argv[0] == str(interpreter)
    assert argv[0] != sys.executable
    assert argv[1:] == ['-m', 'pytest', '-q', 'tests/test_alpha.py']


def test_a_failing_covering_check_is_a_report_not_an_exception(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)

    def boom(_workdir):
        raise RuntimeError('graph exploded')

    monkeypatch.setattr(covering, 'module_map', boom)

    report = _run(cover_files(workdir, ['alpha.py']))

    assert report.ran is False
    assert report.reason == 'error'
    assert 'graph exploded' in report.render()


def test_the_workdir_venv_wins_over_uv(tmp_path, monkeypatch):
    import os

    workdir = tmp_path / 'repo'
    sub = workdir / '.venv' / ('Scripts' if os.name == 'nt' else 'bin')
    sub.mkdir(parents=True)
    interpreter = sub / ('python.exe' if os.name == 'nt' else 'python')
    interpreter.write_text('', encoding='utf-8')
    (workdir / 'pyproject.toml').write_text(
        '[project]\nname = "x"\n', encoding='utf-8')
    monkeypatch.setattr(covering.shutil, 'which', lambda _name: '/usr/bin/uv')

    argv = covering.pytest_argv(workdir, ['tests/test_a.py'])

    assert argv[0] == str(interpreter)
    assert argv[1:] == ['-m', 'pytest', '-q', 'tests/test_a.py']


# --- the kept map: one file re-parsed per edit, never the whole tree --------


def test_the_map_is_kept_and_only_a_changed_file_is_parsed_again(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    (workdir / 'lonely.py').write_text('SOLO = 1\n', encoding='utf-8')
    parsed: list[str] = []
    real = covering.import_targets_of

    def counting(f, root, files, by_module):
        parsed.append(f.relative_to(root).as_posix())
        return real(f, root, files, by_module)

    monkeypatch.setattr(covering, 'import_targets_of', counting)

    covering.module_map(workdir)
    assert sorted(parsed) == ['alpha.py', 'lonely.py', 'tests/test_alpha.py']

    covering._MAP_CACHE.clear()  # a fresh session reads the kept map
    parsed.clear()
    covering.module_map(workdir)
    assert parsed == [], 'the kept map was thrown away and rebuilt'

    (workdir / 'alpha.py').write_text(
        ALPHA_SOURCE + '\nX = 1\n', encoding='utf-8')
    covering.module_map(workdir)
    assert parsed == ['alpha.py']


# --- nearest first: the changed file's own tests run, the rest are named ----


def test_the_nearest_tests_run_first_and_the_rest_are_left_for_the_full_run(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    (workdir / 'beta.py').write_text(
        'import alpha\n'
        '\n'
        '\n'
        'def total():\n'
        '    return alpha.add(1, 1)\n',
        encoding='utf-8',
    )
    for i in range(12):
        (workdir / 'tests' / f'test_far{i}.py').write_text(
            'import beta\n'
            '\n'
            '\n'
            'def test_total():\n'
            '    assert beta.total() == 2\n',
            encoding='utf-8',
        )
    calls = _fake_runner(monkeypatch, _Captured(code=0, stdout='1 passed'))
    monkeypatch.setattr(covering, '_now', lambda: 1000.0)  # map build costs 0

    report = _run(cover_files(workdir, ['alpha.py']))

    ran = calls[0]
    assert report.tests[0] == 'tests/test_alpha.py'  # the direct test leads
    # no file ever timed: 6 s assumed each, so the 30 s budget pays for 5
    assert len(report.tests) == 5
    # argv: interpreter, -m, pytest, -q, then the one path this call runs
    assert len(ran) == 4 + 1
    assert 'tests/test_alpha.py' in ran
    assert len(report.left_for_full_run) == 13 - 5
    assert not set(report.left_for_full_run) & set(report.tests)
    text = report.render()
    assert 'left for the full run' in text
    assert report.left_for_full_run[0] in text


def test_helpers_under_a_tests_directory_are_not_run_as_tests(tmp_path):
    workdir = _seed(tmp_path)
    (workdir / 'tests' / 'conftest.py').write_text(
        'import alpha\n', encoding='utf-8')
    (workdir / 'tests' / 'fleet.py').write_text(
        'import alpha\n', encoding='utf-8')

    assert covering_tests(workdir, ['alpha.py']) == ['tests/test_alpha.py']


def test_adding_a_file_re_parses_the_kept_map(tmp_path, monkeypatch):
    """An unchanged import can resolve differently once a file exists, so a
    structural change throws the whole kept map away."""
    workdir = _seed(tmp_path)
    parsed: list[str] = []
    real = covering.import_targets_of

    def counting(f, root, files, by_module):
        parsed.append(f.relative_to(root).as_posix())
        return real(f, root, files, by_module)

    monkeypatch.setattr(covering, 'import_targets_of', counting)
    covering.module_map(workdir)
    assert sorted(parsed) == ['alpha.py', 'tests/test_alpha.py']

    (workdir / 'helpers.py').write_text('X = 1\n', encoding='utf-8')
    parsed.clear()
    covering.module_map(workdir)
    assert sorted(parsed) == ['alpha.py', 'helpers.py', 'tests/test_alpha.py']


def test_a_junk_kept_map_is_ignored_rather_than_fatal(tmp_path):
    workdir = _seed(tmp_path)
    cache = covering._map_cache_file(workdir)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps({'workdir': str(workdir), 'tree': 'stale', 'files': {
            'alpha.py': ['not', 'an', 'entry'], 'gone.py': 7}}),
        encoding='utf-8',
    )
    covering._MAP_CACHE.clear()

    assert covering.module_map(workdir) == {
        'alpha.py': [], 'tests/test_alpha.py': ['alpha.py']}


def test_a_new_covering_test_refreshes_the_left_for_full_run_list(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    for i in range(14):
        (workdir / 'tests' / f'test_more{i}.py').write_text(
            'from alpha import add\n'
            '\n'
            '\n'
            'def test_add():\n'
            '    assert add(1, 2) == 3\n',
            encoding='utf-8',
        )
    calls = _fake_runner(monkeypatch, _Captured(code=0, stdout='1 passed'))
    monkeypatch.setattr(covering, '_now', lambda: 1000.0)  # map build costs 0

    first = _run(cover_files(workdir, ['alpha.py']))
    (workdir / 'tests' / 'test_more14.py').write_text(
        'from alpha import add\n', encoding='utf-8')
    second = _run(cover_files(workdir, ['alpha.py']))

    # 15 covering tests, none ever timed: 6 s assumed each, 30 s budget -> 5 run
    assert len(first.tests) == 5
    assert len(first.left_for_full_run) == 10
    later = set(second.tests) | set(second.left_for_full_run)
    assert 'tests/test_more14.py' in later
    assert len(calls) > 1, 'the memo answered a test list it had not seen'
