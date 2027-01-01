# CodingDude — a personal coding agent.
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
"""The shell tool's description, its timeout, and `wait_for` (#502).

From the 30-day tool-waste scan: 53 bash-isms (`grep is not recognized`), 19
shell calls that timed out with their output thrown away, and 140 polling
calls that slept 584 minutes waiting for CI. Each test here pins one fix.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelRetry

from codingdude import tools as tools_mod
from codingdude.approvals import ApprovalPolicy
from codingdude.processes import ProcessRegistry
from codingdude.tools import (
    MAX_SHELL_SLEEP_SECONDS,
    MAX_SHELL_TIMEOUT_SECONDS,
    Captured,
    build_shell_toolset,
    run_captured,
    sleep_seconds,
)


def _ctx():
    from pydantic_ai._run_context import RunContext
    from pydantic_ai.usage import RunUsage

    return RunContext(
        deps=None, model=None, usage=RunUsage(), messages=[], tracer=None,
        retries={}, workspace=None,
    )


def _call(toolset, name: str, **args):
    async def go():
        ctx = _ctx()
        tools = await toolset.get_tools(ctx)
        assert name in tools, f'tool {name!r} not in the toolset'
        return await toolset.call_tool(name, args, ctx=ctx, tool=tools[name])

    return asyncio.run(go())


def _shell_toolset(tmp_path: Path, registry=None):
    return build_shell_toolset(
        tmp_path, ApprovalPolicy(yolo=True), shell_bin='powershell',
        registry=registry)


# --- rule 2: the description the model actually reads -----------------------


def test_the_shell_description_says_powershell_and_its_replacements(tmp_path):
    description = asyncio.run(
        _shell_toolset(tmp_path).get_tools(_ctx())
    )['shell'].tool_def.description or ''

    assert 'PowerShell' in description
    for replacement in ('Select-String', '-Tail', '-replace', '.scratch'):
        assert replacement in description


def test_a_payload_over_30kb_is_met_with_a_split_instruction(tmp_path):
    from codingdude.tools import build_toolset

    toolset = build_toolset(tmp_path, ApprovalPolicy(yolo=True))
    tools = asyncio.run(toolset.get_tools(_ctx()))

    for name in ('write_file', 'edit_file', 'edit_symbol'):
        assert '30 KB' in (tools[name].tool_def.description or ''), name


# --- rule 2: the timeout is limited, and its output is kept -----------------


@pytest.mark.parametrize('command, expected', [
    ('Start-Sleep -Seconds 300', 300.0),
    ('Start-Sleep -Milliseconds 1500', 1.5),
    ('Start-Sleep 45', 45.0),
    ('sleep 20', 20.0),
    ('timeout /t 40', 40.0),
    ('echo hi; Start-Sleep -Seconds 10', 10.0),
    ('Select-String -Path a.txt -Pattern "sleep 60"', 0.0),
    ('echo hi', 0.0),
])
def test_sleep_seconds_reads_the_sleep_a_command_would_do(command, expected):
    assert sleep_seconds(command) == expected


def test_a_long_sleep_is_refused_and_points_at_wait_for(tmp_path):
    toolset = _shell_toolset(tmp_path)

    with pytest.raises(ModelRetry) as caught:
        _call(toolset, 'shell',
              command=f'Start-Sleep -Seconds {MAX_SHELL_SLEEP_SECONDS + 30}')

    assert 'wait_for' in str(caught.value)


# --- rule: a checkout outside the project folder is refused (R118) ----------


def test_a_clone_outside_the_project_is_refused(tmp_path):
    toolset = _shell_toolset(tmp_path)

    with pytest.raises(ModelRetry) as caught:
        _call(toolset, 'shell', command='git clone https://x/y G:/elsewhere/y')

    assert str(tmp_path.resolve()) in str(caught.value)


def test_a_worktree_add_outside_the_project_is_refused(tmp_path):
    toolset = _shell_toolset(tmp_path)

    with pytest.raises(ModelRetry) as caught:
        _call(toolset, 'shell', command='git worktree add G:/elsewhere/wt -b b')

    assert str(tmp_path.resolve()) in str(caught.value)


def test_a_worktree_add_inside_the_project_is_allowed(tmp_path, monkeypatch):
    async def fake_run_captured(argv, **kwargs):
        return Captured(code=0, stdout='ok', stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)
    toolset = _shell_toolset(tmp_path)

    answer = _call(toolset, 'shell', command='git worktree add .codingdude-worktrees/x -b b')

    assert 'exit code: 0' in answer


def test_a_clone_with_no_path_is_allowed(tmp_path, monkeypatch):
    async def fake_run_captured(argv, **kwargs):
        return Captured(code=0, stdout='ok', stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)
    toolset = _shell_toolset(tmp_path)

    answer = _call(toolset, 'shell', command='git clone https://x/y')

    assert 'exit code: 0' in answer


def test_a_clone_inside_the_project_is_allowed(tmp_path, monkeypatch):
    async def fake_run_captured(argv, **kwargs):
        return Captured(code=0, stdout='ok', stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)
    toolset = _shell_toolset(tmp_path)

    answer = _call(toolset, 'shell', command=f'git clone https://x/y {tmp_path}/y')

    assert 'exit code: 0' in answer


def test_a_clone_with_a_cd_inside_the_project_is_allowed(tmp_path, monkeypatch):
    async def fake_run_captured(argv, **kwargs):
        return Captured(code=0, stdout='ok', stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)
    toolset = _shell_toolset(tmp_path)

    answer = _call(toolset, 'shell', command=f'cd {tmp_path} && git clone https://x/y')

    assert 'exit code: 0' in answer


def test_a_clone_with_a_cd_outside_the_project_is_refused(tmp_path):
    toolset = _shell_toolset(tmp_path)

    with pytest.raises(ModelRetry) as caught:
        _call(toolset, 'shell', command='cd G:/elsewhere && git clone https://x/y')

    assert str(tmp_path.resolve()) in str(caught.value)


# --- rule: quoted paths with spaces are one token (R118) --------------------


def test_a_quoted_worktree_add_outside_the_project_is_refused(tmp_path):
    toolset = _shell_toolset(tmp_path)

    with pytest.raises(ModelRetry) as caught:
        _call(toolset, 'shell', command='git worktree add "G:/elsewhere/wt dir" -b b')

    assert str(tmp_path.resolve()) in str(caught.value)


def test_a_quoted_clone_outside_the_project_is_refused(tmp_path):
    toolset = _shell_toolset(tmp_path)

    with pytest.raises(ModelRetry) as caught:
        _call(toolset, 'shell', command='git clone https://x/y "G:/elsewhere/repo dir"')

    assert str(tmp_path.resolve()) in str(caught.value)


def test_a_quoted_path_inside_the_project_is_allowed(tmp_path, monkeypatch):
    async def fake_run_captured(argv, **kwargs):
        return Captured(code=0, stdout='ok', stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)
    toolset = _shell_toolset(tmp_path)

    answer = _call(toolset, 'shell', command=f'git clone https://x/y "{tmp_path}/y dir"')

    assert 'exit code: 0' in answer


def test_a_quoted_windows_path_keeps_its_backslashes(tmp_path):
    toolset = _shell_toolset(tmp_path)

    with pytest.raises(ModelRetry) as caught:
        _call(toolset, 'shell', command='git worktree add "C:\\somewhere else\\repo" -b b')

    assert "'C:\\\\somewhere else\\\\repo'" in str(caught.value)


def test_the_shell_timeout_is_capped(tmp_path, monkeypatch):
    seen: list[int] = []

    async def fake_run_captured(argv, **kwargs):
        seen.append(kwargs['timeout'])
        return Captured(code=0, stdout='ok', stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)
    toolset = _shell_toolset(tmp_path)

    _call(toolset, 'shell', command='echo hi', timeout=999_999)

    assert seen == [MAX_SHELL_TIMEOUT_SECONDS]


def test_a_timed_out_command_returns_the_output_it_had(tmp_path, monkeypatch):
    async def fake_run_captured(argv, **kwargs):
        assert kwargs['keep_partial'] is True
        return Captured(code=-1, stdout='line one\nline two', stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)

    answer = _call(_shell_toolset(tmp_path), 'shell', command='echo hi',
                   timeout=5)

    assert 'timed out after 5s' in answer
    assert 'line one' in answer


def test_run_captured_keeps_the_output_of_a_killed_command(tmp_path):
    script = 'import time; print("started", flush=True); time.sleep(30)'
    cap = asyncio.run(run_captured(
        [sys.executable, '-c', script], cwd=tmp_path, timeout=2,
        keep_partial=True))

    assert cap is not None
    assert cap.code == -1
    assert 'started' in cap.stdout


# --- rule 3: wait_for returns as soon as the thing ends ---------------------


def test_wait_for_a_process_returns_when_the_registry_says_it_ended(tmp_path):
    registry = ProcessRegistry()
    registry.register(4711, 'uv run pytest')
    toolset = _shell_toolset(tmp_path, registry=registry)

    def finish_soon():
        time.sleep(0.3)
        registry.finish(4711, status='exited', exit_code=0)

    # `asyncio.run` inside `_call` cannot share a thread with the sleep, so the
    # finish is scheduled before the wait starts.
    finish_soon()
    started = time.monotonic()
    answer = _call(toolset, 'wait_for', pid='4711', timeout=30)

    assert 'exited' in answer
    assert 'exit code 0' in answer
    assert time.monotonic() - started < 30


def test_wait_for_a_process_that_never_ends_says_so_without_killing(
        tmp_path, monkeypatch):
    registry = ProcessRegistry()
    registry.register(os.getpid(), 'long job')  # this test's own live process
    toolset = _shell_toolset(tmp_path, registry=registry)
    monkeypatch.setattr(tools_mod.asyncio, 'sleep', _instant_sleep)

    answer = _call(toolset, 'wait_for', pid=str(os.getpid()), timeout=1)

    assert 'still running after 1s' in answer
    assert registry.snapshot()[0]['status'] == 'running'


async def _instant_sleep(_seconds):
    """A sleep that does not sleep: the wait loop is what is under test."""
    return None


def test_wait_for_a_ci_run_returns_the_conclusion(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    async def fake_run_captured(argv, **kwargs):
        calls.append([str(a) for a in argv])
        return Captured(code=0, stdout=json.dumps({
            'status': 'completed', 'conclusion': 'success',
            'displayTitle': 'CI', 'headSha': 'abc',
        }), stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)

    answer = _call(_shell_toolset(tmp_path), 'wait_for', ci='123456')

    assert 'completed: success' in answer
    assert calls[0][:3] == ['gh', 'run', 'view']


def test_wait_for_a_ci_run_that_is_still_running_times_out_honestly(
        tmp_path, monkeypatch):
    async def fake_run_captured(argv, **kwargs):
        return Captured(code=0, stdout=json.dumps(
            {'status': 'in_progress', 'conclusion': None,
             'displayTitle': 'CI'}), stderr='')

    monkeypatch.setattr(tools_mod, 'run_captured', fake_run_captured)
    monkeypatch.setattr(tools_mod.asyncio, 'sleep', _instant_sleep)

    answer = _call(_shell_toolset(tmp_path), 'wait_for', ci='123456', timeout=1)

    assert 'still in_progress after 1s' in answer


def test_wait_for_without_a_target_is_a_retry_not_a_crash(tmp_path):
    with pytest.raises(ModelRetry):
        _call(_shell_toolset(tmp_path), 'wait_for')
