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
"""One gates run at a time on this PC (#504).

Two sessions that both run `gates.bat` would load mypy and the test workers
twice, and memory is tight. `gates.bat` starts itself again through this file,
which holds a lock for as long as that run takes; the next one waits.

The lock belongs to the open file, not to the file's existence: the operating
system releases it when the process ends, however it ends, so a crashed run
never blocks the next one.

Usage: python tools/gate_lock.py <command> [args...]
"""
from __future__ import annotations

import os
import subprocess  # nosec B404 - runs the gate command it is given
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

#: Set for the command, so a gate started from inside a gate does not wait for
#: the run it is part of.
HELD_ENV = 'CODEDUDE_GATES_HELD'
LOCK_NAME = 'codingdude-gates.lock'


def lock_file() -> Path:
    """One file for every copy of the project: the PC is what is shared."""
    return Path(tempfile.gettempdir()) / LOCK_NAME


def _try_lock(fd: int) -> bool:
    try:
        if sys.platform == 'win32':
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def only_gate(path: Path | None = None, poll_seconds: float = 1.0) -> Iterator[None]:
    """Hold the gate lock, waiting for whoever has it. Closing releases it."""
    fd = os.open(path or lock_file(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            print('[gates] another gates run is busy on this PC - waiting for it ...',
                  flush=True)
            started = time.monotonic()
            while not _try_lock(fd):
                time.sleep(poll_seconds)
            print(f'[gates] waited {time.monotonic() - started:.0f} s', flush=True)
        yield
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    command = sys.argv[1:] if argv is None else argv
    if not command:
        print('usage: gate_lock.py <command> [args...]', file=sys.stderr)
        return 2
    with only_gate():
        return subprocess.run(  # nosec B603 - gates.bat itself, no shell
            command, env={**os.environ, HELD_ENV: '1'}).returncode


if __name__ == '__main__':
    raise SystemExit(main())
