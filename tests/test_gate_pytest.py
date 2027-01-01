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
"""The gate's pytest invocation (#503): 4 workers for the suite, serial for named files.

`tools/gate_pytest.py` is the one definition `gates.bat` and CI both run, so
the worker count is asserted here on the argv builder and on real `pytest`
collection: the same node ids under 4 workers as serially.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 - test fixture spawns pytest only, argv list
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gate_pytest as gate  # noqa: E402 - after the sys.path insert by design


def test_the_full_suite_runs_on_four_workers_by_default():
    # The default pin must not read the ambient PYTEST_WORKERS override.
    assert gate.gate_argv([], {}) == ["-q", "-n", "4"]


def test_the_worker_count_honours_the_override():
    assert gate.gate_argv([], {"PYTEST_WORKERS": "2"}) == ["-q", "-n", "2"]
    assert gate.gate_argv([], {"PYTEST_WORKERS": " 8 "}) == ["-q", "-n", "8"]


def test_an_empty_override_keeps_the_default():
    # CI passes the repo variable straight through, so an unset variable is ''.
    assert gate.gate_argv([], {"PYTEST_WORKERS": ""}) == ["-q", "-n", "4"]


def test_zero_workers_is_the_serial_escape_hatch():
    assert gate.gate_argv([], {"PYTEST_WORKERS": "0"}) == ["-q", "-n", "0"]


def test_a_bad_worker_count_is_refused_by_name():
    with pytest.raises(ValueError, match="PYTEST_WORKERS"):
        gate.gate_argv([], {"PYTEST_WORKERS": "4x"})
    with pytest.raises(ValueError, match="PYTEST_WORKERS"):
        gate.gate_argv([], {"PYTEST_WORKERS": "-1"})


def test_named_test_files_run_without_workers():
    assert gate.gate_argv(["tests/test_x.py"]) == ["-q", "tests/test_x.py"]
    assert gate.gate_argv(["tests/a.py", "tests/b.py"]) == [
        "-q", "tests/a.py", "tests/b.py"]


def test_full_keeps_workers_and_watchdog_under_options():
    argv = gate.gate_argv(["--full", "-k", "foo"], {})
    assert argv == ["-q", "-n", "4", "-k", "foo"]
    assert gate.arm_watchdog(["--full", "--lf"], {}).seconds == 30
    assert gate.gate_argv(["--full", "--lf"], {"PYTEST_WORKERS": "2"}) == [
        "-q", "-n", "2", "--lf"]


def test_the_same_node_ids_under_four_workers_as_serial(tmp_path):
    (tmp_path / "test_alpha.py").write_text(
        "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n",
        encoding="utf-8")
    (tmp_path / "test_beta.py").write_text(
        "def test_three():\n    assert True\n", encoding="utf-8")

    def collect(*extra: str) -> set[str]:
        out = subprocess.run(  # nosec B603 - fixed argv, tmp_path fixture only
            [sys.executable, "-m", "pytest", "--collect-only", "-q", *extra],
            cwd=tmp_path, capture_output=True, text=True, timeout=60,
            check=False)
        assert out.returncode == 0, out.stdout + out.stderr
        return {ln.strip() for ln in out.stdout.splitlines() if "::" in ln}

    serial = collect()
    parallel = collect("-n", "4")
    assert len(serial) == 3
    assert serial == parallel


def test_linger_seconds_defaults_to_30_and_reads_the_env():
    assert gate.linger_seconds({}) == 30
    assert gate.linger_seconds({"GATE_LINGER_SECONDS": "2"}) == 2.0
    assert gate.linger_seconds({"GATE_LINGER_SECONDS": ""}) == 30


def test_a_bad_linger_seconds_is_refused_by_name():
    for bad in ("0", "-1", "abc"):
        with pytest.raises(ValueError, match="GATE_LINGER_SECONDS"):
            gate.linger_seconds({"GATE_LINGER_SECONDS": bad})


def test_watchdog_is_not_armed_for_named_test_files():
    assert gate.arm_watchdog(["tests/test_x.py"], {}) is None
    assert gate.arm_watchdog([], {"GATE_LINGER_SECONDS": "2"}).seconds == 2.0


def test_the_watchdog_dumps_real_stacks_when_a_passing_suite_leaves_a_thread_hanging(tmp_path):
    (tmp_path / "test_hanging.py").write_text(
        "import threading, time\n"
        "def _hang():\n"
        "    time.sleep(60)\n"
        "_t = threading.Thread(target=_hang, name=\"sleepy_thread\")\n"
        "_t.start()\n"
        "def test_ok():\n"
        "    assert True\n",
        encoding="utf-8")
    out = subprocess.run(  # nosec B603 - fixed argv, tmp_path fixture only
        [sys.executable, str(ROOT / "tools" / "gate_pytest.py")],
        cwd=tmp_path,
        env=os.environ | {"GATE_LINGER_SECONDS": "2", "PYTEST_WORKERS": "0"},
        capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode == 0, out.stderr
    assert "pytest still alive" in out.stderr
    assert "thread stacks:" in out.stderr
    assert "sleepy_thread" in out.stderr
    assert "test_hanging.py" in out.stderr
    assert "time.sleep" in out.stderr


def test_the_watchdog_never_turns_a_failure_into_a_pass(tmp_path):
    (tmp_path / "test_hanging.py").write_text(
        "import threading, time\n"
        "def _hang():\n"
        "    time.sleep(60)\n"
        "_t = threading.Thread(target=_hang, name=\"sleepy_thread\")\n"
        "_t.start()\n"
        "def test_ok():\n"
        "    assert False\n",
        encoding="utf-8")
    out = subprocess.run(  # nosec B603 - fixed argv, tmp_path fixture only
        [sys.executable, str(ROOT / "tools" / "gate_pytest.py")],
        cwd=tmp_path,
        env=os.environ | {"GATE_LINGER_SECONDS": "2", "PYTEST_WORKERS": "0"},
        capture_output=True, text=True, timeout=60, check=False)
    assert out.returncode != 0
    assert "pytest still alive" in out.stderr
    assert "thread stacks:" in out.stderr
    assert "sleepy_thread" in out.stderr
    assert "test_hanging.py" in out.stderr
    assert "time.sleep" in out.stderr
