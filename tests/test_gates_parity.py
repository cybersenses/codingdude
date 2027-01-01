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
"""The local gate and CI must check the same thing, and pytest must be bounded.

Two defects this pins (#368):

* `gates.bat` linted ``src tests tools`` while CI linted ``src tests bench.py``,
  so a ``bench.py`` edit passed locally and failed CI — a manufactured re-run.
* Nothing bounded a single test, so one hung test burned the whole 30-minute
  job cap instead of failing in two minutes naming itself.
"""

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ruff_targets(path: Path) -> set[str]:
    """The path arguments of the one `ruff check` invocation in a gate script."""
    text = path.read_text(encoding="utf-8")
    match = re.search(r"ruff check ([^|&\n\r]+)", text)
    assert match, f"no 'ruff check' invocation in {path.name}"
    return set(match.group(1).split())


def test_local_gate_and_ci_lint_the_same_targets() -> None:
    local = _ruff_targets(ROOT / "gates.bat")
    ci = _ruff_targets(ROOT / ".github" / "workflows" / "ci.yml")

    assert local == ci, (
        "gates.bat and CI lint different targets "
        f"(local only: {sorted(local - ci)}, CI only: {sorted(ci - local)})"
    )
    # Both directories were missing from one side or the other at some point.
    assert {"tools", "bench.py"} <= local


def test_no_live_doc_restates_a_different_ruff_target_set() -> None:
    """Mentioning the lint command is fine; mentioning a *different* one is drift.

    code-design.md is deliberately excluded: it is a historical journal whose
    "gates this round" lines record the command that actually ran at the time,
    so rewriting them would falsify the record rather than fix a drift.
    """
    local = _ruff_targets(ROOT / "gates.bat")
    live_docs = ("CONTRIBUTING.md", "README.md", "docs/TECHNICAL-DESIGN-MANUAL.md")

    for name in live_docs:
        path = ROOT / name
        if not path.exists():
            continue
        for captured in re.findall(r"ruff check ([`\w./ -]*)", path.read_text(encoding="utf-8")):
            # Drop backticks and flags: `ruff check --fix` states no target set.
            restated = {t.strip("`") for t in captured.split() if t.strip("`")[:1] != "-"}
            if not restated:
                continue  # a bare `ruff check` mention states no target set
            assert restated == local, f"{name} restates the ruff targets as {sorted(restated)}"


def test_pytest_is_bounded_so_one_hang_cannot_burn_the_job_cap() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    timeout = pyproject["tool"]["pytest"]["ini_options"].get("timeout")
    assert isinstance(timeout, int) and timeout > 0, "pytest has no per-test timeout"

    dev = " ".join(pyproject["dependency-groups"]["dev"])
    assert "pytest-timeout" in dev, "pytest-timeout is not declared, so the setting is inert"


def test_local_gate_and_ci_run_the_same_pytest_runner() -> None:
    """#503: one runner, one worker count, both gates.

    The count is `DEFAULT_WORKERS` in the runner and `PYTEST_WORKERS` is the
    override; restating either number in gates.bat or ci.yml is the drift this
    pins out.
    """
    sys.path.insert(0, str(ROOT / "tools"))
    import gate_pytest

    dev = " ".join(tomllib.loads(
        (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )["dependency-groups"]["dev"])
    assert "pytest-xdist" in dev, "pytest-xdist is not declared, so -n has nothing to run on"

    local = (ROOT / "gates.bat").read_text(encoding="utf-8")
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert re.search(r"uv run python tools\\gate_pytest\.py %\*", local), (
        "gates.bat does not hand its arguments to the gate pytest runner")
    assert 'if "%~1"==""' in local and "tools\\gate_changed.py" in local, (
        "gates.bat with no arguments must run the changed-files covering gate")
    assert 'if "%~1"=="--full"' in local, (
        "gates.bat --full must route to the full-suite runner")
    sys.path.insert(0, str(ROOT / "tools"))
    import gate_changed  # noqa: F401 - the default gate script must exist
    assert "PYTEST_WORKERS: ${{ vars.PYTEST_WORKERS }}" in ci, (
        "ci.yml does not pass the PYTEST_WORKERS repository variable")
    assert "run: uv run python tools/gate_pytest.py" in ci, (
        "ci.yml does not run the gate pytest runner")
    for name, text in (("gates.bat", local), ("ci.yml", ci)):
        assert not re.search(r"-n\s+\d", text), (
            f"{name} restates the worker count instead of PYTEST_WORKERS")

    assert gate_pytest.DEFAULT_WORKERS == "4"
    # The default pin must not read the ambient PYTEST_WORKERS override.
    assert gate_pytest.gate_argv([], {}) == ["-q", "-n", "4"]


def test_no_live_doc_states_a_different_worker_count() -> None:
    """CONTRIBUTING restates the default in prose; a changed default must not
    leave that sentence lying.
    """
    sys.path.insert(0, str(ROOT / "tools"))
    import gate_pytest

    for name in ("CONTRIBUTING.md", "README.md", "docs/TECHNICAL-DESIGN-MANUAL.md"):
        path = ROOT / name
        if not path.exists():
            continue
        for count in re.findall(r"(\d+) worker", path.read_text(encoding="utf-8")):
            assert count == gate_pytest.DEFAULT_WORKERS, (
                f"{name} states {count} workers but the runner defaults to"
                f" {gate_pytest.DEFAULT_WORKERS}")
