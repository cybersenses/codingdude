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
"""The cheap local gate: changed files -> their covering tests (#496)."""
from __future__ import annotations

import shutil
import subprocess  # nosec B404 - test fixture spawns git only, argv list
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gate_changed  # noqa: E402 - after the sys.path insert by design
import gate_pytest  # noqa: E402 - after the sys.path insert by design


def _git(workdir: Path, *args: str) -> None:
    git = shutil.which("git") or "git"
    subprocess.run(  # nosec B603 B607 - fixed argv, test repo only
        [git, *args], cwd=workdir, capture_output=True, check=True,
        env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
             "PATH": __import__("os").environ["PATH"]})


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "alpha.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "src" / "beta.py").write_text("B = 1\n", encoding="utf-8")
    (repo / "tests" / "test_alpha.py").write_text(
        "from src.alpha import A\n\ndef test_a():\n    assert A == 1\n",
        encoding="utf-8")
    (repo / "tests" / "test_beta.py").write_text(
        "from src.beta import B\n\ndef test_b():\n    assert B == 1\n",
        encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_changed_files_reports_modified_and_untracked_not_deleted(tmp_path):
    repo = _repo(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("N = 1\n", encoding="utf-8")
    (repo / "src" / "beta.py").unlink()
    assert gate_changed.changed_files(repo) == ["src/alpha.py", "src/new.py"]


def test_changed_files_includes_committed_branch_changes(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    (repo / "src" / "alpha.py").write_text("A = 3\n", encoding="utf-8")
    _git(repo, "commit", "-am", "change alpha")
    assert gate_changed.changed_files(repo) == ["src/alpha.py"]


def test_related_tests_are_only_the_covering_files(tmp_path):
    repo = _repo(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    changed = gate_changed.changed_files(repo)
    tests = gate_changed.related_tests(repo, changed)
    assert tests == ["tests/test_alpha.py"]


def test_run_calls_pytest_with_the_covering_files(tmp_path):
    repo = _repo(tmp_path)
    (repo / "src" / "beta.py").write_text("B = 2\n", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_pytest(argv, plugins=None):
        seen.append(list(argv))
        return 0

    assert gate_changed.run(repo, pytest_main=fake_pytest) == 0
    assert seen == [["-q", "tests/test_beta.py"]]


def test_run_with_no_changes_runs_nothing(tmp_path):
    repo = _repo(tmp_path)
    seen: list[list[str]] = []
    assert gate_changed.run(repo, pytest_main=seen.append) == 0
    assert seen == []


def _repo_chain(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "alpha.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "src" / "beta.py").write_text(
        "from src.alpha import A\n\nB = A\n", encoding="utf-8")
    (repo / "tests" / "test_alpha.py").write_text(
        "from src.alpha import A\n\ndef test_a():\n    assert A == 1\n",
        encoding="utf-8")
    (repo / "tests" / "test_beta.py").write_text(
        "from src.beta import B\n\ndef test_b():\n    assert B == 1\n",
        encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_covering_tests_within_distance_zero_changed_test_file(tmp_path):
    repo = _repo_chain(tmp_path)
    (repo / "tests" / "test_alpha.py").write_text("A = 2\n", encoding="utf-8")
    changed = gate_changed.changed_files(repo)
    assert changed == ["tests/test_alpha.py"]
    from codingdude.covering import covering_tests_within
    assert covering_tests_within(repo, changed, 1) == ["tests/test_alpha.py"]


def test_covering_tests_within_distance_one_importing_changed_module(tmp_path):
    repo = _repo_chain(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    changed = gate_changed.changed_files(repo)
    assert changed == ["src/alpha.py"]
    from codingdude.covering import covering_tests_within
    assert covering_tests_within(repo, changed, 1) == ["tests/test_alpha.py"]


def test_covering_tests_within_excludes_distance_two(tmp_path):
    repo = _repo_chain(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    changed = gate_changed.changed_files(repo)
    from codingdude.covering import covering_tests_within
    assert covering_tests_within(repo, changed, 1) == ["tests/test_alpha.py"]


def test_run_distance_two_not_run_and_left_for_ci_line(tmp_path, capsys):
    repo = _repo_chain(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_pytest(argv, plugins=None):
        seen.append(list(argv))
        return 0

    assert gate_changed.run(repo, pytest_main=fake_pytest) == 0
    assert seen == [["-q", "tests/test_alpha.py"]]
    out = capsys.readouterr().out
    assert "[gates] 1 covering test file(s) left for CI" in out


def _repo_six_tests(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "alpha.py").write_text("A = 1\n", encoding="utf-8")
    for i in range(6):
        (repo / "tests" / f"test_alpha_{i}.py").write_text(
            "from src.alpha import A\n\ndef test_a():\n    assert A == 1\n",
            encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_run_with_six_covering_files_adds_n_workers(tmp_path, monkeypatch):
    """#514: the worker count is read from the env, so pin the env, not the
    ambient one: a machine with PYTEST_WORKERS set must not fail this test."""
    monkeypatch.setenv("PYTEST_WORKERS", "2")
    repo = _repo_six_tests(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_pytest(argv, plugins=None):
        seen.append(list(argv))
        return 0

    assert gate_changed.run(repo, pytest_main=fake_pytest) == 0
    assert seen == [["-q", "-n", "2", "tests/test_alpha_0.py", "tests/test_alpha_1.py", "tests/test_alpha_2.py", "tests/test_alpha_3.py", "tests/test_alpha_4.py", "tests/test_alpha_5.py"]]


def test_run_with_six_covering_files_arms_the_whole_suite_watchdog(tmp_path):
    repo = _repo_six_tests(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    plugins_seen: list[list] = []

    def fake_pytest(argv, plugins=None):
        plugins_seen.append(plugins)
        return 0

    assert gate_changed.run(repo, pytest_main=fake_pytest) == 0
    assert len(plugins_seen) == 1
    watchdog = plugins_seen[0][0]
    assert isinstance(watchdog, gate_pytest.Watchdog)
    # the documented default delay, as a literal: comparing against
    # gate_pytest.linger_seconds() would agree even if the default drifted
    assert watchdog.seconds == 30.0


def test_run_with_five_covering_files_has_no_n(tmp_path):
    repo = _repo_six_tests(tmp_path)
    (repo / "tests" / "test_alpha_5.py").unlink()
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "drop one")
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_pytest(argv, plugins=None):
        seen.append(list(argv))
        return 0

    assert gate_changed.run(repo, pytest_main=fake_pytest) == 0
    assert seen == [["-q", "tests/test_alpha_0.py", "tests/test_alpha_1.py", "tests/test_alpha_2.py", "tests/test_alpha_3.py", "tests/test_alpha_4.py"]]


def test_a_screen_test_goes_to_its_own_runner_not_to_pytest(tmp_path, monkeypatch):
    """#507: pytest answers `not found` to a .ts file and runs nothing."""
    from codingdude import covering

    repo = _repo(tmp_path)
    (repo / "src" / "alpha.py").write_text("A = 2\n", encoding="utf-8")
    monkeypatch.setattr(
        covering, "covering_tests_within",
        lambda *_: ["tests/test_alpha.py", "frontend/src/a.test.ts"])
    screen: list[str] = []
    monkeypatch.setattr(
        gate_changed, "_run_js", lambda _dir, rel: screen.append(rel) or 0)
    python: list[list[str]] = []
    assert gate_changed.run(
        repo, pytest_main=lambda argv, **_: python.append(argv) or 0) == 0
    assert screen == ["frontend/src/a.test.ts"]
    assert python == [["-q", "tests/test_alpha.py"]]
