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
"""The gate's pytest invocation (#503): the full suite on workers, named files serially.

`gates.bat` and CI both run this file, so the worker count has ONE definition
(`DEFAULT_WORKERS`) and ONE override (`PYTEST_WORKERS`, the repo variable of the
same name in CI). Passing test paths — the iteration loop `gates.bat
tests/test_x.py` — runs them in this process with no workers: xdist's startup
would cost more than the few tests save.

A whole-suite run also arms a watchdog plugin (`Watchdog`): if leftover
threads keep the process alive past the session, it prints every live
thread's real stack to stderr and exits with the recorded exitstatus — a
failed run never exits 0. `GATE_LINGER_SECONDS` (default 30) sets the delay.
`tools/gate_changed.py` arms the same watchdog for its workers run (#514).

Usage: python tools/gate_pytest.py [pytest args...]
"""
from __future__ import annotations

import os
import sys
import threading
import traceback
from collections.abc import Sequence

DEFAULT_WORKERS = '4'
WORKERS_ENV = 'PYTEST_WORKERS'
LINGER_ENV = 'GATE_LINGER_SECONDS'
LINGER_SECONDS = 30


def workers(env: dict[str, str] | None = None) -> str:
    """The worker count: `PYTEST_WORKERS` when set, else `DEFAULT_WORKERS`.

    `0` is kept: pytest-xdist's own serial mode, the escape hatch for
    reproducing a failure the workers hide. Validated here, at the boundary:
    pytest-xdist also accepts `-n auto`/`-n logical`, but a typo like `-n 4x`
    would reach xdist as a crash instead of a readable message.
    """
    raw = ((env if env is not None else os.environ).get(WORKERS_ENV) or '').strip()
    value = raw or DEFAULT_WORKERS
    if not value.isdigit():
        raise ValueError(
            f'{WORKERS_ENV}={raw!r} is not a worker count: use a non-negative'
            f' integer (default {DEFAULT_WORKERS}, 0 for serial)')
    return value


FULL_FLAG = '--full'


def parse_gate_args(args: Sequence[str]) -> tuple[bool, list[str]]:
    """(is a whole-suite run, pytest args left after dropping --full).

    A whole-suite run is no arguments, or an explicit `--full`; the flag lets
    `-k` / `--lf` ride along without being mistaken for a named-file run.
    """
    rest = list(args)
    full = FULL_FLAG in rest
    if full:
        rest.remove(FULL_FLAG)
    return (full or not args), rest


def gate_argv(args: list[str], env: dict[str, str] | None = None) -> list[str]:
    """pytest argv for `args`: `-n <workers>` only for the whole suite.

    `--full -k expr` is still the whole suite: the options select tests inside
    it, they do not turn off the workers.
    """
    full, rest = parse_gate_args(args)
    argv = ['-q']
    if full:
        argv += ['-n', workers(env)]
    return argv + rest


def linger_seconds(env: dict[str, str] | None = None) -> float:
    """The linger delay in seconds: `GATE_LINGER_SECONDS` when set, else 30.

    Validated here, at the boundary: a non-number or a zero/negative value is
    refused with a readable message instead of a pytest crash.
    """
    raw = ((env if env is not None else os.environ).get(LINGER_ENV) or '').strip()
    if not raw:
        return float(LINGER_SECONDS)
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(
            f'{LINGER_ENV}={raw!r} is not a number of seconds') from None
    if value <= 0:
        raise ValueError(
            f'{LINGER_ENV}={raw!r} must be a positive number of seconds')
    return value


def end_xdist_workers(config) -> None:
    """Best-effort end of leftover xdist workers; prints a reason on failure."""
    try:
        dsession = config.pluginmanager.getplugin('dsession')
        if dsession is None:
            return
        dsession.nodemanager.group.terminate(timeout=2)
    except Exception as exc:
        print(f'[gates] could not stop xdist workers: {exc}', file=sys.stderr)


class Watchdog:
    """A pytest plugin that dumps live thread stacks if the suite exits late."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.exitstatus: int | None = None
        self.config = None
        self.timer: threading.Timer | None = None

    def pytest_sessionfinish(self, session, exitstatus) -> None:
        self.exitstatus = exitstatus
        self.config = session.config
        self.timer = threading.Timer(self.seconds, self._fire)
        self.timer.daemon = True
        self.timer.start()

    def cancel(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def _fire(self) -> None:
        print(
            f'pytest still alive {self.seconds:g}s after the session finished'
            ' - thread stacks:',
            file=sys.stderr)
        frames = sys._current_frames()
        for thread in threading.enumerate():
            if not thread.is_alive():
                continue
            print(f'{thread.name}:', file=sys.stderr)
            for line in traceback.format_stack(frames.get(thread.ident)):
                print(line, file=sys.stderr, end='')
        if self.config is not None:
            end_xdist_workers(self.config)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(self.exitstatus if self.exitstatus is not None else 0)


def arm_watchdog(args: list[str], env: dict[str, str] | None = None):
    """The watchdog for a whole-suite or `--full` run; None for named files.

    A named-file run here is serial (`-n` takes a watchdog on its own, see
    `tools/gate_changed.py`).
    """
    full, _rest = parse_gate_args(args)
    if not full:
        return None
    return Watchdog(linger_seconds(env))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        gate = gate_argv(args)
    except ValueError as exc:
        print(f'[gates] {exc}', file=sys.stderr)
        return 2
    import pytest

    watchdog = arm_watchdog(args)
    if watchdog is None:
        return int(pytest.main(gate))
    return int(pytest.main(gate, plugins=[watchdog]))


if __name__ == '__main__':
    raise SystemExit(main())
