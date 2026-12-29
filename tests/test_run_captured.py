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
"""run_captured: shared subprocess capture helper (subprocess-runner dedup)."""
import asyncio
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from codingdude.processes import ProcessRegistry, _pid_alive
from codingdude.tools import run_captured


async def _gone(pid: int, within: float = 10.0) -> bool:
    """True once `pid` has exited; polls, so it neither races nor guesses.

    `_pid_alive` asks whether the process has *exited*. This file used to ask
    whether `OpenProcess` succeeds, which stays true for a dead process while
    anyone (here: asyncio's own transport) still holds a handle to it.
    """
    deadline = time.monotonic() + within
    while _pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


async def _pid_from(marker: Path, within: float = 20.0) -> int:
    """The pid a child published at `marker` (written whole, then renamed)."""
    deadline = time.monotonic() + within
    while not marker.exists():
        assert time.monotonic() < deadline, f'{marker.name} was never written'
        await asyncio.sleep(0.02)
    return int(marker.read_text())


#: A parent whose grandchild publishes its pid at argv[1]; both then sleep.
TREE_SCRIPT = textwrap.dedent('''
    import subprocess, sys, time
    code = (
        "import os, sys, time, pathlib;"
        "p = pathlib.Path(sys.argv[1]); t = p.with_suffix('.tmp');"
        "t.write_text(str(os.getpid())); t.replace(p); time.sleep(60)"
    )
    subprocess.Popen([sys.executable, "-c", code, sys.argv[1]])
    time.sleep(60)
''')


def _tree(tmp_path: Path) -> tuple[list[str], Path]:
    script = tmp_path / '_tree_parent.py'
    script.write_text(TREE_SCRIPT)
    marker = tmp_path / 'gc.pid'
    return [sys.executable, str(script), str(marker)], marker


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows handle semantics')
def test_an_exited_process_with_an_open_handle_reads_as_dead():
    """#494: the probe the kill tests rest on, pinned on the case that fooled
    the old one - `Popen` still holds the handle of the process it killed."""
    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    assert _pid_alive(proc.pid)
    proc.kill()
    proc.wait()
    assert not _pid_alive(proc.pid)


@pytest.mark.asyncio
async def test_run_captured_captures_code_and_output(tmp_path: Path):
    cap = await run_captured(
        [sys.executable, '-c', 'print("hello")'], cwd=tmp_path, timeout=30)
    assert cap is not None
    assert cap.code == 0
    assert 'hello' in cap.stdout


@pytest.mark.asyncio
async def test_run_captured_timeout_kills_and_returns_none(tmp_path: Path):
    cap = await run_captured(
        [sys.executable, '-c', 'import time; time.sleep(30)'],
        cwd=tmp_path, timeout=2)
    assert cap is None


@pytest.mark.asyncio
async def test_run_captured_combined_strips(tmp_path: Path):
    cap = await run_captured(
        [sys.executable, '-c', 'print("out")'], cwd=tmp_path, timeout=30)
    assert cap is not None
    assert cap.combined == 'out'


# R21 (#34): a grandchild that inherits stdout/stderr keeps the pipes open
# after the parent exits, so communicate() blocks to the full timeout and
# run_captured reports a false timeout, losing the parent's real output.
GRANDCHILD_SCRIPT = textwrap.dedent('''
    import subprocess, sys, time
    # grandchild inherits stdout and sleeps well past the timeout
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
    print("parent done")
''')

# Windows-only defect (handle inheritance); grandchild sleep > timeout so a
# regression waits instead of returning promptly.
@pytest.mark.skipif(sys.platform != 'win32', reason='Windows pipe inheritance')
@pytest.mark.asyncio
async def test_run_captured_returns_when_parent_exits_despite_grandchild(
        tmp_path: Path):
    script = tmp_path / '_grandchild_parent.py'
    script.write_text(GRANDCHILD_SCRIPT)
    t0 = time.monotonic()
    cap = await run_captured([sys.executable, str(script)], cwd=tmp_path,
                             timeout=5)
    elapsed = time.monotonic() - t0
    assert cap is not None, 'parent completion lost to grandchild-held pipe'
    assert cap.code == 0
    assert 'parent done' in cap.stdout
    assert elapsed < 4, f'blocked {elapsed:.1f}s past parent exit'


# R30 #61 / #494: cancelling run_captured (claims-retry wait_for) must kill the
# whole tree - otherwise bash + grandchildren survive, hold the pipes, and the
# worker's Proactor loop can never close (worker exit hang).
async def test_run_captured_cancellation_kills_the_tree(tmp_path: Path):
    registry = ProcessRegistry(on_event=None)
    argv, marker = _tree(tmp_path)
    task = asyncio.create_task(run_captured(
        argv, cwd=tmp_path, timeout=60, registry=registry))
    grandchild = await _pid_from(marker)
    (record,) = registry.snapshot()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # No wait here: the child is reaped before the cancellation propagates.
    assert not _pid_alive(record['pid']), 'cancelled command outlived its task'
    assert await _gone(grandchild), 'cancellation left the grandchild running'


async def test_run_captured_cancellation_is_recorded_as_killed(tmp_path: Path):
    """#494: a cancelled command stayed `running` in the registry forever."""
    registry = ProcessRegistry(on_event=None)
    argv, marker = _tree(tmp_path)
    task = asyncio.create_task(run_captured(
        argv, cwd=tmp_path, timeout=60, registry=registry))
    await _pid_from(marker)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (record,) = registry.snapshot()
    assert record['status'] == 'killed'


# R30 #61: the timeout path must kill the whole tree, not just the direct
# child - a surviving grandchild keeps the pipes open and wedges shutdown.
async def test_run_captured_timeout_kills_grandchild_tree(tmp_path: Path):
    argv, marker = _tree(tmp_path)
    cap = await run_captured(argv, cwd=tmp_path, timeout=5)
    assert cap is None
    assert await _gone(await _pid_from(marker)), (
        'timeout killed the direct child but the grandchild tree survived')


async def test_run_captured_returns_even_when_the_tree_kill_fails(
    tmp_path: Path, monkeypatch,
):
    """#494: `taskkill` is itself a process with a timeout. When it failed the
    timeout path waited forever for an exit nobody had caused."""
    import codingdude.tools as tools_mod

    monkeypatch.setattr(tools_mod, '_kill_tree_sync', lambda pid: None)
    registry = ProcessRegistry(on_event=None)
    cap = await asyncio.wait_for(
        run_captured([sys.executable, '-c', 'import time; time.sleep(60)'],
                     cwd=tmp_path, timeout=1, registry=registry),
        timeout=20)
    assert cap is None
    (record,) = registry.snapshot()
    assert await _gone(record['pid'])


async def test_run_captured_missing_binary_returns_readable_error(tmp_path: Path):
    """#146: a spawn failure (missing binary) surfaces as tool output, not
    an exception that kills the run."""
    cap = await run_captured(['definitely-not-a-real-binary-xyz'],
                             cwd=tmp_path, timeout=10)
    assert cap is not None
    assert cap.code == -1
    assert 'definitely-not-a-real-binary-xyz' in cap.stderr or \
        'FileNotFoundError' in cap.stderr


async def test_run_captured_spawn_oserror_returns_readable_error(
    tmp_path: Path, monkeypatch,
):
    """#146: OSError at spawn (e.g. WinError 206, command line too long)
    becomes a Captured with the OS message, not a raised exception."""
    import codingdude.tools as tools_mod

    async def boom(*a, **kw):
        raise OSError(206, 'The filename or extension is too long')

    monkeypatch.setattr(tools_mod.asyncio, 'create_subprocess_exec', boom)
    cap = await run_captured(['git', 'status'], cwd=tmp_path, timeout=10)
    assert cap is not None
    assert cap.code == -1
    assert 'too long' in cap.stderr
