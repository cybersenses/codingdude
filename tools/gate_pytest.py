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

Usage: python tools/gate_pytest.py [pytest args...]
"""
from __future__ import annotations

import os
import sys

DEFAULT_WORKERS = '4'
WORKERS_ENV = 'PYTEST_WORKERS'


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


def gate_argv(args: list[str], env: dict[str, str] | None = None) -> list[str]:
    """pytest argv for `args`: `-n <workers>` only for the whole suite."""
    argv = ['-q']
    if not args:
        argv += ['-n', workers(env)]
    return argv + list(args)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        gate = gate_argv(args)
    except ValueError as exc:
        print(f'[gates] {exc}', file=sys.stderr)
        return 2
    import pytest

    return int(pytest.main(gate))


if __name__ == '__main__':
    raise SystemExit(main())
