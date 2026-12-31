# CodingDude - a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or (at
# your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""#496 rules 1-3: the covering budget, its remembered timings, and deferral.

Seam: `codingdude.covering` selects covering test files by a wall-clock budget
and last time's per-file durations, runs one pytest per file, and reports only
what finished; the toolset records edits and checks once, when the agent moves
on. Everything stubs `run_captured` and the clock: no subprocess, no network.
"""

import asyncio
import json
from pathlib import Path

import pytest
from pydantic_ai.toolsets import FunctionToolset

from codingdude import covering
from codingdude.config import load_config

ALPHA_SOURCE = 'def add(a, b):\n    return a + b\n'


class _Captured:
    """Stand-in for `codingdude.tools.Captured` with the three fields read."""

    def __init__(self, code: int, stdout: str = '', stderr: str = '') -> None:
        self.code = code
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture(autouse=True)
def _clean_caches(tmp_path, monkeypatch):
    """No test may read or write the real kept map or timing file."""
    cache = tmp_path / 'kept-caches'
    monkeypatch.setattr(
        covering, '_map_cache_file',
        lambda workdir: cache / f'map-{Path(workdir).name}.json')
    monkeypatch.setattr(
        covering, '_seconds_file',
        lambda workdir: cache / f'times-{Path(workdir).name}.json')
    covering.reset_memo()
    covering._MAP_CACHE.clear()
    yield
    covering.reset_memo()
    covering._MAP_CACHE.clear()


class _Clock:
    """A fake `perf_counter`: only the covering run's own waits move it."""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


def _run(coro):
    return asyncio.run(coro)


def _seed(tmp_path: Path) -> Path:
    """A repo whose three test files all import `alpha.py` (and `beta.py`)."""
    workdir = tmp_path / 'repo'
    (workdir / 'tests').mkdir(parents=True)
    (workdir / 'alpha.py').write_text(ALPHA_SOURCE, encoding='utf-8')
    (workdir / 'beta.py').write_text(
        'import alpha\n\n\ndef total():\n    return alpha.add(1, 1)\n',
        encoding='utf-8')
    for name, module in (('test_a', 'alpha'), ('test_b', 'alpha'),
                         ('test_c', 'alpha')):
        (workdir / 'tests' / f'{name}.py').write_text(
            f'import {module}\n\n\ndef test_ok():\n    assert {module}\n',
            encoding='utf-8')
    return workdir


def _fake_runner(monkeypatch, clock, cost, code=0, stdout='1 passed',
                 calls=None, kwargs_seen=None, fail_on=None):
    """Stub `run_captured`: advance the fake clock by `cost[file]` per call."""
    calls = calls if calls is not None else []

    async def fake_run_captured(argv, **kwargs):
        calls.append([str(arg) for arg in argv])
        if kwargs_seen is not None:
            kwargs_seen.append(kwargs)
        name = Path(argv[-1]).stem
        clock.t += float(cost.get(name, 0.0))
        if fail_on is not None and name == fail_on:
            return _Captured(1, 'FAILED tests/test_a.py::test_ok\n')
        if code == 'none':
            return None
        return _Captured(code, stdout)

    monkeypatch.setattr(covering, 'run_captured', fake_run_captured)
    return calls


# --- rule 1: a 30 s budget, as a setting ------------------------------------


def test_the_budget_defaults_to_30_seconds_and_is_a_setting(tmp_path):
    assert covering.COVER_BUDGET_SECONDS == 30
    assert load_config(tmp_path / 'home').covering.budget_seconds == 30

    home = tmp_path / 'home2'
    home.mkdir()
    (home / 'config.toml').write_text(
        '[covering]\nbudget_seconds = 12\n', encoding='utf-8')

    assert load_config(home).covering.budget_seconds == 12


def test_a_non_positive_budget_is_refused(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'config.toml').write_text(
        '[covering]\nbudget_seconds = 0\n', encoding='utf-8')

    with pytest.raises(ValueError, match='budget_seconds'):
        load_config(home)


def test_choose_tests_takes_the_nearest_that_fit_and_always_the_nearest():
    ordered = ['tests/a.py', 'tests/b.py', 'tests/c.py']
    seconds = {'tests/a.py': 10.0, 'tests/b.py': 20.0}

    run_now, left = covering.choose_tests(ordered, seconds, 30)
    assert run_now == ['tests/a.py', 'tests/b.py']
    assert left == ['tests/c.py']

    # the nearest one runs however long it took last time
    run_now, left = covering.choose_tests(
        ['tests/huge.py', 'tests/small.py'], {'tests/huge.py': 300.0}, 30)
    assert run_now == ['tests/huge.py']
    assert left == ['tests/small.py']


def test_choose_tests_estimates_an_unknown_file_from_the_known_ones():
    ordered = ['tests/a.py', 'tests/b.py', 'tests/x.py']
    seconds = {'tests/a.py': 1.0, 'tests/b.py': 15.0}
    # unknown x estimated at the median of (1, 15) = 8 -> 1 + 15 + 8 > 20
    run_now, left = covering.choose_tests(ordered, seconds, 20)
    assert run_now == ['tests/a.py', 'tests/b.py']
    assert left == ['tests/x.py']

    # nothing known: each file is ASSUMED_TEST_SECONDS
    run_now, left = covering.choose_tests(ordered, {}, 13)
    assert run_now == ['tests/a.py', 'tests/b.py']
    assert left == ['tests/x.py']
    assert covering.ASSUMED_TEST_SECONDS == 6.0


def test_the_covering_run_is_one_pytest_per_file_and_its_time_is_remembered(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    calls = _fake_runner(
        monkeypatch, clock, {'test_a': 4.0, 'test_b': 2.0, 'test_c': 5.0})

    report = _run(covering.cover_files(workdir, ['alpha.py'],
                                       budget_seconds=60))

    assert len(calls) == 3
    for argv in calls:
        named = [arg for arg in argv if arg.startswith('tests/')]
        assert len(named) == 1
        assert named[0].endswith('.py') and 'test_' in Path(named[0]).name
    assert report.reason == 'passed'
    assert len(report.tests) == 3
    assert report.left_for_full_run == ()
    stored = json.loads(covering._seconds_file(workdir).read_text(
        encoding='utf-8'))
    assert stored['seconds'] == {
        'tests/test_a.py': 4.0, 'tests/test_b.py': 2.0,
        'tests/test_c.py': 5.0,
    }


def test_a_remembered_duration_keeps_a_slow_file_out_of_the_next_run(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    cost = {'test_a': 1.0, 'test_b': 15.0, 'test_c': 10.0}
    _fake_runner(monkeypatch, clock, cost)
    first = _run(covering.cover_files(workdir, ['alpha.py'],
                                      budget_seconds=60))
    assert first.reason == 'passed'
    assert len(first.tests) == 3

    (workdir / 'alpha.py').write_text(
        ALPHA_SOURCE + '\nX = 1\n', encoding='utf-8')  # memo misses
    calls = _fake_runner(monkeypatch, clock, cost)
    second = _run(covering.cover_files(workdir, ['alpha.py'],
                                       budget_seconds=20))

    assert second.reason == 'passed-so-far'
    # 1 + 15 = 16 fits, + 10 = 26 does not: the slow file stays for the full run
    assert list(second.tests) == ['tests/test_a.py', 'tests/test_b.py']
    assert list(second.left_for_full_run) == ['tests/test_c.py']
    assert [Path(c[-1]).stem for c in calls] == ['test_a', 'test_b']


def test_the_covering_toolset_hands_its_budget_to_the_seam(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    _fake_runner(monkeypatch, clock, {'test_a': 1.0, 'test_b': 15.0,
                                      'test_c': 10.0})
    covering.remember_seconds(workdir, 'tests/test_a.py', 1.0)
    covering.remember_seconds(workdir, 'tests/test_b.py', 15.0)
    covering.remember_seconds(workdir, 'tests/test_c.py', 10.0)
    toolset = covering.covering_toolset([_edit_toolset()], workdir,
                                        budget_seconds=20)

    assert toolset.budget_seconds == 20
    _run(_call(toolset, 'edit_file', path='alpha.py'))
    report = _run(covering.flush_covering([toolset]))

    assert report is not None
    assert report.reason == 'passed-so-far'
    assert list(report.tests) == ['tests/test_a.py', 'tests/test_b.py']
    assert list(report.left_for_full_run) == ['tests/test_c.py']


def test_later_files_are_given_only_what_is_left_of_the_budget(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    seen: list[dict] = []
    _fake_runner(monkeypatch, clock,
                 {'test_a': 5.0, 'test_b': 1.0, 'test_c': 1.0},
                 kwargs_seen=seen)

    _run(covering.cover_files(workdir, ['alpha.py'], budget_seconds=40))

    # The nearest file always runs, but never past the budget: the clock is
    # the limit, so one slow file cannot hold the check open to the hard cap.
    assert 30.0 <= seen[0]['timeout'] <= 40.0
    assert seen[1]['timeout'] <= 35.0  # the rest only what the budget left
    assert covering.COVER_TIMEOUT_SECONDS >= 30


def test_the_map_build_is_charged_to_the_same_budget(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    seen: list[dict] = []
    _fake_runner(monkeypatch, clock, {'test_a': 1.0}, kwargs_seen=seen)
    real_order = covering.covering_order

    def slow_map(wd, changed):
        ordered = real_order(wd, changed)
        clock.t += 25.0  # the cold map build
        return ordered

    monkeypatch.setattr(covering, 'covering_order', slow_map)

    report = _run(covering.cover_files(workdir, ['alpha.py'],
                                       budget_seconds=30))

    # 25 s of the 30 s budget went to the map: the nearest file runs, with the
    # 5 s that is left, never a fresh 30 s of its own.
    assert len(seen) == 1, 'the nearest file always runs, no other fits'
    assert seen[0]['timeout'] == 5
    assert list(report.tests) == ['tests/test_a.py']
    assert report.reason == 'passed-so-far'


# --- rule 2: the report never claims more than it knows ---------------------


def test_a_spent_budget_reports_passed_so_far_and_keeps_what_finished(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    _fake_runner(monkeypatch, clock,
                 {'test_a': 20.0, 'test_b': 20.0, 'test_c': 20.0})

    report = _run(covering.cover_files(workdir, ['alpha.py'],
                                       budget_seconds=30))

    assert report.reason == 'passed-so-far'
    assert len(report.tests) >= 1
    assert set(report.tests) | set(report.left_for_full_run) == {
        'tests/test_a.py', 'tests/test_b.py', 'tests/test_c.py'}
    assert not set(report.tests) & set(report.left_for_full_run)
    text = report.render()
    assert (f'passed so far, {len(report.left_for_full_run)} files left for '
            'the full run') in text
    assert 'timed out' not in text
    assert 'failed' not in text


def test_a_real_failure_is_reported_at_once(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    calls = _fake_runner(monkeypatch, clock,
                         {'test_a': 1.0, 'test_b': 1.0, 'test_c': 1.0},
                         fail_on='test_a')

    report = _run(covering.cover_files(workdir, ['alpha.py'],
                                       budget_seconds=30))

    assert report.reason == 'failed'
    assert len(calls) == 1
    assert report.failing == ('tests/test_a.py::test_ok',)
    assert 'tests/test_a.py::test_ok' in report.render()
    assert set(report.left_for_full_run) == {
        'tests/test_b.py', 'tests/test_c.py'}


def test_a_file_killed_at_the_cap_is_left_for_the_full_run_not_timed_out(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    _fake_runner(monkeypatch, clock, {'test_a': 1.0}, code='none')

    report = _run(covering.cover_files(workdir, ['alpha.py'],
                                       budget_seconds=30))

    assert report.reason != 'timeout'
    assert report.tests == ()
    assert 'tests/test_a.py' in report.left_for_full_run
    text = report.render()
    # #502: nothing finished, so nothing is called passed - not "passed so far".
    assert report.reason == 'no-test-finished'
    assert 'passed' not in text
    assert 'no test file finished inside the budget' in text
    assert 'timed out' not in text


# --- rule 3: once per group of edits, not per edit --------------------------


def _ctx():
    """Minimal RunContext for tool enumeration (see test_covering.py)."""
    from pydantic_ai._run_context import RunContext
    from pydantic_ai.usage import RunUsage

    return RunContext(
        deps=None, model=None, usage=RunUsage(), messages=[], tracer=None,
        retries={}, workspace=None,
    )


async def _call(wrapped, name: str, **args):
    ctx = _ctx()
    tools = await wrapped.get_tools(ctx)
    tool = tools.get(name)
    assert tool is not None, f'tool {name!r} not found in toolset'
    return await wrapped.call_tool(name, args, ctx=ctx, tool=tool)


def _edit_toolset():
    def edit_file(path: str) -> str:
        """Edit a file."""
        return f'edited {path}'

    def read_file(path: str) -> str:
        """Read a file."""
        return f'contents of {path}'

    return FunctionToolset([edit_file, read_file])


def test_an_edit_runs_nothing_and_the_next_tool_call_flushes_the_group(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    calls = _fake_runner(monkeypatch, clock,
                         {'test_a': 1.0, 'test_b': 1.0, 'test_c': 1.0})
    wrapped = covering.covering_toolset([_edit_toolset()], workdir)

    first = _run(_call(wrapped, 'edit_file', path='alpha.py'))
    second = _run(_call(wrapped, 'edit_file', path='beta.py'))

    assert calls == [], 'an edit must not run the covering tests'
    assert first == 'edited alpha.py'
    assert second == 'edited beta.py'

    third = _run(_call(wrapped, 'read_file', path='alpha.py'))

    assert len(calls) == 3  # one covering check for the whole group
    assert third.startswith('contents of alpha.py')
    assert 'covering tests: passed (3 files)' in third
    assert 'tests/test_a.py' in third


def test_no_new_edit_means_no_covering_run(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    calls = _fake_runner(monkeypatch, clock, {'test_a': 1.0})
    wrapped = covering.covering_toolset([_edit_toolset()], workdir)

    _run(_call(wrapped, 'read_file', path='alpha.py'))
    assert calls == []

    _run(_call(wrapped, 'edit_file', path='alpha.py'))
    _run(_call(wrapped, 'read_file', path='alpha.py'))
    assert len(calls) == 3

    again = _run(_call(wrapped, 'read_file', path='alpha.py'))
    assert len(calls) == 3, 'unchanged code is not tested again'
    assert 'covering tests' not in again


def test_flush_covering_runs_a_pending_group_once(tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    _fake_runner(monkeypatch, clock, {'test_a': 1.0})
    wrapped = covering.covering_toolset([_edit_toolset()], workdir)

    assert _run(covering.flush_covering([wrapped])) is None

    _run(_call(wrapped, 'edit_file', path='alpha.py'))
    report = _run(covering.flush_covering([wrapped]))

    assert report is not None
    assert report.reason == 'passed'
    assert _run(covering.flush_covering([wrapped])) is None


# --- #502: what the check may claim, and who runs a JS/TS test --------------


def test_a_check_where_no_test_finished_is_never_called_passed(
        tmp_path, monkeypatch):
    workdir = _seed(tmp_path)
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    # the nearest file alone outruns the whole budget: it is killed, nothing ran
    _fake_runner(monkeypatch, clock, {'test_a': 40.0}, code='none')

    report = _run(covering.cover_files(workdir, ['alpha.py'],
                                       budget_seconds=30))

    assert report.tests == ()
    assert report.reason == 'no-test-finished'
    rendered = report.render()
    assert 'passed' not in rendered
    assert 'no test file finished' in rendered


def test_a_ts_test_is_given_the_repo_runner_not_pytest(tmp_path):
    workdir = tmp_path / 'js'
    workdir.mkdir()
    (workdir / 'package.json').write_text(
        json.dumps({'devDependencies': {'vitest': '^2.0.0'}}), encoding='utf-8')

    vitest = covering.test_argv(workdir, 'src/a.test.ts')
    assert vitest[0].lower().endswith(('npx', 'npx.cmd', 'npx.exe'))
    assert vitest[1:] == ['--no-install', 'vitest', 'run', 'src/a.test.ts']
    py_argv = covering.test_argv(workdir, 'tests/test_a.py')
    assert 'pytest' in py_argv and py_argv[-1] == 'tests/test_a.py'

    (workdir / 'package.json').write_text(
        json.dumps({'devDependencies': {'jest': '^29.0.0'}}), encoding='utf-8')
    jest = covering.test_argv(workdir, 'src/a.test.ts')
    assert jest[1:] == ['--no-install', 'jest', 'src/a.test.ts']


def test_a_ts_covering_run_never_hands_pytest_a_ts_file(tmp_path, monkeypatch):
    workdir = tmp_path / 'js'
    (workdir / 'src').mkdir(parents=True)
    (workdir / 'src' / 'util.ts').write_text(
        'export const add = (a: number, b: number) => a + b;\n',
        encoding='utf-8')
    (workdir / 'src' / 'util.test.ts').write_text(
        "import { add } from './util';\n", encoding='utf-8')
    (workdir / 'package.json').write_text(
        json.dumps({'devDependencies': {'vitest': '^2.0.0'}}), encoding='utf-8')
    clock = _Clock()
    monkeypatch.setattr(covering, '_now', clock)
    calls = _fake_runner(monkeypatch, clock, {'util.test': 1.0})

    report = _run(covering.cover_files(workdir, ['src/util.ts'],
                                       budget_seconds=30))

    assert calls, 'the covering test must actually run'
    assert calls[0][1:] == ['--no-install', 'vitest', 'run', 'src/util.test.ts']
    assert 'pytest' not in ' '.join(calls[0])
    assert report.reason == 'passed'
