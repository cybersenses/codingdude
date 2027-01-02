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
"""#504: two gates runs on one PC wait for each other."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / 'tools' / 'gate_lock.py'


def _gate(tmp_path, code: str, **env) -> subprocess.Popen:
    # its own temp folder, so a real gates run on this PC is not waited for
    return subprocess.Popen(
        [sys.executable, str(LOCK), sys.executable, '-c', code],
        env={**os.environ, 'TMPDIR': str(tmp_path), 'TEMP': str(tmp_path),
             'TMP': str(tmp_path), **env},
        stdout=subprocess.PIPE, text=True)


def _until(path: Path) -> None:
    deadline = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < deadline, f'{path.name} never came'
        time.sleep(0.05)


def _hold(tmp_path) -> subprocess.Popen:
    """A gate that runs until `release` exists."""
    first = _gate(tmp_path, (
        'import pathlib, time\n'
        f'home = pathlib.Path({str(tmp_path)!r})\n'
        '(home / "first").touch()\n'
        'while not (home / "release").exists(): time.sleep(0.05)\n'))
    _until(tmp_path / 'first')
    return first


def _touch(tmp_path, name: str) -> str:
    return f'import pathlib; (pathlib.Path({str(tmp_path)!r}) / {name!r}).touch()'


def test_a_second_gates_run_waits_for_the_first(tmp_path):
    first = _hold(tmp_path)
    second = _gate(tmp_path, _touch(tmp_path, 'second'))
    assert second.stdout is not None
    assert 'waiting' in second.stdout.readline()
    assert not (tmp_path / 'second').exists()
    (tmp_path / 'release').touch()
    assert first.wait(30) == 0 and second.wait(30) == 0
    assert (tmp_path / 'second').exists()


def test_a_killed_run_does_not_block_the_next_one(tmp_path):
    first = _hold(tmp_path)
    first.kill()
    first.wait(30)
    assert _gate(tmp_path, _touch(tmp_path, 'second')).wait(30) == 0
    (tmp_path / 'release').touch()  # ends the killed run's orphan


def test_the_exit_code_is_the_commands(tmp_path):
    assert _gate(tmp_path, 'raise SystemExit(3)').wait(30) == 3


def _gates_start() -> str:
    """The lines of the real gates.bat that start it again through the lock."""
    text = (ROOT / 'gates.bat').read_text(encoding='utf-8')
    return text[text.index('if defined CODEDUDE_GATES_HELD'):text.index('echo [gates] ruff')]


def test_gates_bat_runs_itself_through_the_lock():
    start = _gates_start()
    assert 'tools\\gate_lock.py "%~f0" %*\nexit /b %ERRORLEVEL%\n' in start
    assert start.rstrip().endswith(':gates')


@pytest.mark.skipif(os.name != 'nt', reason='batch files run on Windows only')
@pytest.mark.parametrize(('step', 'code'), [(0, 5), (7, 1)])
def test_batch_arguments_and_exit_code_survive_the_second_start(tmp_path, step, code):
    """A red run ends red, by its last line (5) and by a failed step (1)."""
    start = _gates_start().replace(
        'uv run python tools\\gate_lock.py', f'"{sys.executable}" "{LOCK}"')
    assert str(LOCK) in start
    bat = tmp_path / 'a b.bat'
    bat.write_text(
        '@echo off\n'
        'setlocal\n'
        f'{start}'
        'echo [%~1] [%~2] [%~3]\n'
        f'"{sys.executable}" -c "raise SystemExit({step})" || goto failed\n'
        'exit /b 5\n'
        ':failed\n'
        'exit /b 1\n')
    env = {k: v for k, v in os.environ.items() if k != 'CODEDUDE_GATES_HELD'}
    ran = subprocess.run(
        [str(bat), '--full', '-k', 'one or two'], capture_output=True, text=True,
        env={**env, 'TEMP': str(tmp_path), 'TMP': str(tmp_path)}, timeout=60)
    assert '[--full] [-k] [one or two]' in ran.stdout
    assert ran.returncode == code
