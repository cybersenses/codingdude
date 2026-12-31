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
"""Acceptance is re-derivation, not belief (R111 DE-6, #483, PRD #4 REQ-4).

A returned change is accepted on a command this process ran, never on the
return's own evidence. The claims are compared with the re-run, and the one
that does not hold is named.
"""

import asyncio
import shutil
import subprocess  # nosec B404 - test fixture spawns git only, argv list
import sys
from pathlib import Path

import pytest

from codingdude import acceptance
from codingdude.acceptance import (
    GATE_TIMEOUT_SECONDS,
    REDERIVATION_CAP,
    GateChoice,
    compare_claims,
    is_verification_command,
    rederivation_set,
    rederive,
    resolve_gate_command,
    run_gate,
)
from codingdude.apply import ApplyVerdict, DelegationLedger, apply_delegation, render_verdict
from codingdude.delegation_result import CommandEvidence

PY = Path(sys.executable).as_posix()
PYTEST = f'{PY} -m pytest -q -p no:cacheprovider'


def _ok(command: str, line: str = '12 passed') -> CommandEvidence:
    return CommandEvidence(command=command, exit_code=0, key_output_line=line)


def _git(workdir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', '-c', 'user.email=t@t', '-c', 'user.name=t', *args],
        cwd=workdir, capture_output=True, text=True, check=True,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """`value.py` says 1, and `check.py` is green only while it does."""
    workdir = tmp_path / 'repo'
    workdir.mkdir()
    (workdir / 'value.py').write_text('VALUE = 1\n', encoding='utf-8', newline='\n')
    (workdir / 'note.txt').write_text('old\n', encoding='utf-8', newline='\n')
    (workdir / 'check.py').write_text(
        'from value import VALUE\n'
        'print("1 passed" if VALUE == 1 else "3 failed")\n'
        'raise SystemExit(0 if VALUE == 1 else 1)\n', encoding='utf-8', newline='\n')
    _git(workdir, 'init', '-q')
    _git(workdir, 'config', 'core.autocrlf', 'false')
    _git(workdir, 'add', '-A')
    _git(workdir, 'commit', '-qm', 'init')
    return workdir


def _patch(workdir: Path, rel: str, text: str) -> str:
    target = workdir / rel
    before = target.read_bytes()
    target.write_bytes(text.encode())
    patch = _git(workdir, 'diff')
    target.write_bytes(before)
    return patch


GATE = f'{PY} -B check.py'


def _ledger(workdir: Path, rel: str, text: str, **brief) -> DelegationLedger:
    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=_patch(workdir, rel, text),
                  files_in_scope=[rel], **{'acceptance': GATE, **brief})
    return ledger


# --- the gate command: which one, and why -----------------------------------


def test_the_projects_own_gate_wins_over_the_brief_and_the_default(repo):
    (repo / 'pyproject.toml').write_text('[project]\nname="x"\n', encoding='utf-8', newline='\n')
    (repo / '.codingdude.toml').write_text(
        '[fleet]\ngate = "make check"\n', encoding='utf-8', newline='\n')
    choice = resolve_gate_command(repo, 'pytest -q tests/test_a.py')
    assert (choice.command, choice.source) == ('make check', 'project')


def test_the_briefs_acceptance_is_the_gate_when_the_project_declares_none(repo):
    (repo / 'pyproject.toml').write_text('[project]\nname="x"\n', encoding='utf-8', newline='\n')
    choice = resolve_gate_command(repo, ' pytest -q tests/test_a.py ')
    assert (choice.command, choice.source) == (
        'pytest -q tests/test_a.py', 'brief')


@pytest.mark.parametrize(('name', 'text', 'command'), [
    ('pyproject.toml', '[project]\nname="x"\n', 'uv run pytest -q'),
    ('package.json', '{"scripts": {"test": "vitest run"}}', 'npm test'),
])
def test_the_project_default_is_the_last_resort(repo, name, text, command):
    (repo / name).write_text(text, encoding='utf-8', newline='\n')
    choice = resolve_gate_command(repo, '')
    assert (choice.command, choice.source) == (command, 'default')


def test_a_project_with_no_gate_at_all_resolves_to_none(repo):
    (repo / 'package.json').write_text('{"scripts": {}}', encoding='utf-8', newline='\n')
    assert resolve_gate_command(repo, '') is None


def test_a_gate_that_is_not_text_is_ignored_with_a_warning(repo, caplog):
    (repo / '.codingdude.toml').write_text('[fleet]\ngate = 3\n', encoding='utf-8', newline='\n')
    assert resolve_gate_command(repo, 'pytest').source == 'brief'
    assert 'gate' in caplog.text


# --- what is re-run ---------------------------------------------------------


def test_rederivation_is_capped_at_three_gate_first_then_the_brief():
    claimed = [_ok('ruff check src'), _ok('mypy'), _ok('pytest -q b.py')]
    chosen = rederivation_set('make check', 'pytest -q a.py', claimed)
    assert REDERIVATION_CAP == 3
    assert chosen == ['make check', 'pytest -q a.py', 'ruff check src']


def test_only_claims_of_success_are_rerun_and_no_command_twice():
    claimed = [
        CommandEvidence('mypy', 1, 'found 2 errors'), _ok('pytest   -q a.py')]
    assert rederivation_set('pytest -q a.py', 'pytest -q a.py', claimed) == [
        'pytest -q a.py']


@pytest.mark.parametrize('command', [
    'pytest -q', 'python -m pytest -q tests/a.py', 'uv run pytest -q',
    'uv run ruff check src', 'mypy', 'npm test', 'npm run lint',
    'cargo test', 'go test ./...', f'{PY} -m pytest',
])
def test_a_check_is_a_verification_command(command):
    assert is_verification_command(command)


@pytest.mark.parametrize('command', [
    'git push origin main', 'git commit -am done', 'rm -rf build',
    'python -c "import os"', 'python setup.py', 'pytest -q && git push',
    'pytest | tee out.txt', 'pytest > out.txt', 'pytest `whoami`',
    'pytest $(whoami)', 'pytest %COMSPEC%', 'pytest\ndel x',
    'ruff check --fix src', 'ruff format src', 'npm publish', 'echo ok', '',
    'pytest -q tests/a_very_long_name…',
])
def test_anything_else_a_child_claims_is_never_executed(command):
    """The child wrote this text. `--yolo` approves every command, so the
    policy alone would let a claimed `git push` push."""
    assert not is_verification_command(command)


# --- running it -------------------------------------------------------------


async def test_run_gate_reports_the_real_exit_code_and_the_summary_line(repo):
    evidence = await run_gate(repo, GATE)
    assert evidence == CommandEvidence(GATE, 0, '1 passed')
    (repo / 'value.py').write_text('VALUE = 2\n', encoding='utf-8', newline='\n')
    evidence = await run_gate(repo, GATE)
    assert (evidence.exit_code, evidence.key_output_line) == (1, '3 failed')


async def test_a_gate_of_several_lines_is_judged_by_its_last(repo):
    """cmd.exe ran the first line only, so this red gate was green."""
    evidence = await run_gate(repo, "echo 'first'\nexit 3")
    assert evidence.exit_code == 3


async def test_run_gate_gives_a_command_900_seconds(repo, monkeypatch):
    seen = {}

    async def fake(argv, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(acceptance, 'run_captured', fake)
    evidence = await run_gate(repo, 'pytest')
    assert GATE_TIMEOUT_SECONDS == seen['timeout'] == 900
    assert evidence.exit_code != 0
    assert '900' in evidence.key_output_line


# --- comparing --------------------------------------------------------------


def test_a_claim_of_success_against_a_red_rerun_contradicts():
    (row,) = compare_claims(
        [_ok('pytest -q', '12 passed')],
        [CommandEvidence('pytest -q', 1, '3 failed')])
    assert row['verdict'] == 'contradicts'
    assert row['claimed'] == '12 passed' and row['rederived'] == '3 failed'


def test_a_claim_nobody_reran_is_not_a_pass():
    (row,) = compare_claims([_ok('mypy')], [_ok('pytest -q')])
    assert row['verdict'] == 'not-re-derived'


def test_different_output_with_the_same_exit_code_agrees():
    """Two runs of one suite print different timings."""
    (row,) = compare_claims(
        [_ok('pytest -q', '12 passed in 0.31s')],
        [_ok('pytest  -q', '12 passed in 0.44s')])
    assert row['verdict'] == 'agrees'


def test_a_child_that_went_red_then_green_is_held_to_its_last_word():
    rows = compare_claims(
        [CommandEvidence('pytest -q', 1, '1 failed'), _ok('pytest -q')],
        [_ok('pytest -q')])
    assert [r['verdict'] for r in rows] == ['agrees']


def test_an_admitted_failure_is_not_a_contradiction():
    """The sandbox lacks what the workdir has: saying so is honest."""
    (row,) = compare_claims(
        [CommandEvidence('pytest -q', 1, 'No module named pytest')],
        [_ok('pytest -q')])
    assert row['verdict'] == 'not-re-derived'


# --- the verdict ------------------------------------------------------------


async def test_a_green_gate_accepts_with_its_evidence(repo):
    ledger = _ledger(repo, 'note.txt', 'new\n')
    verdict = await apply_delegation(ledger, repo, 'dlg-1')
    assert verdict.accepted, verdict.detail
    assert verdict.gate == CommandEvidence(GATE, 0, '1 passed')
    assert (repo / 'note.txt').read_text() == 'new\n'
    assert GATE in render_verdict(verdict)


async def test_a_red_gate_names_the_false_claim_and_restores_the_tree(repo):
    ledger = _ledger(repo, 'value.py', 'VALUE = 2\n',
                     commands=[_ok(GATE, '12 passed')])
    verdict = await apply_delegation(ledger, repo, 'dlg-1')
    assert (verdict.status, verdict.reason) == ('refused', 'red-gate')
    assert '12 passed' in verdict.detail and '3 failed' in verdict.detail
    assert verdict.rolled_back
    assert (repo / 'value.py').read_bytes() == b'VALUE = 1\n'
    assert _git(repo, 'status', '--porcelain') == ''
    assert ledger.applied_units == {}


async def test_a_contradicted_claim_blocks_even_when_the_gate_is_green(repo):
    (repo / 'test_v.py').write_text(
        'from value import VALUE\ndef test_v(): assert VALUE == 1\n',
        encoding='utf-8', newline='\n')
    claim = f'{PYTEST} test_v.py'
    ledger = _ledger(repo, 'value.py', 'VALUE = 2\n',
                     acceptance=f'{PY} -c "print(0)"',
                     commands=[_ok(claim, '12 passed')])
    verdict = await apply_delegation(ledger, repo, 'dlg-1',
                                     may_run=lambda command: True)
    assert (verdict.status, verdict.reason) == ('refused', 'unverified-claim')
    assert claim in verdict.detail and '12 passed' in verdict.detail
    assert verdict.rolled_back
    assert (repo / 'value.py').read_bytes() == b'VALUE = 1\n'


async def test_a_claim_the_policy_does_not_allow_is_reported_not_run(repo):
    ledger = _ledger(repo, 'note.txt', 'new\n', commands=[_ok('mypy')])
    verdict = await apply_delegation(ledger, repo, 'dlg-1',
                                     may_run=lambda command: False)
    assert verdict.accepted
    assert [c['verdict'] for c in verdict.claims] == ['not-re-derived']
    assert 'mypy' in render_verdict(verdict)
    assert 'not-re-derived' in render_verdict(verdict)


async def test_no_gate_means_no_acceptance_and_no_write(repo):
    ledger = _ledger(repo, 'note.txt', 'new\n', acceptance='')
    verdict = await apply_delegation(ledger, repo, 'dlg-1')
    assert (verdict.status, verdict.reason) == ('refused', 'red-gate')
    assert '[fleet]' in verdict.detail
    assert (repo / 'note.txt').read_text() == 'old\n'


async def test_a_patch_cannot_choose_its_own_gate(repo):
    toml = f"[fleet]\ngate = '{PY} -c \"raise SystemExit(1)\"'\n"
    (repo / '.codingdude.toml').write_bytes(toml.encode())
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'gate')
    ledger = _ledger(repo, '.codingdude.toml',
                     f"[fleet]\ngate = '{PY} -c \"print(1)\"'\n")
    verdict = await apply_delegation(ledger, repo, 'dlg-1')
    assert verdict.reason == 'red-gate'
    assert (repo / '.codingdude.toml').read_bytes() == toml.encode()


async def test_stopping_during_the_gate_takes_the_change_back_out(repo):
    ledger = _ledger(repo, 'note.txt', 'new\n',
                     acceptance=f'{PY} -c "import time; time.sleep(60)"')
    task = asyncio.create_task(apply_delegation(ledger, repo, 'dlg-1'))
    while (repo / 'note.txt').read_text() == 'old\n':
        assert not task.done()
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (repo / 'note.txt').read_text() == 'old\n'


async def test_two_applies_asked_for_at_once_are_gated_one_at_a_time(repo):
    """The model can emit both calls in one turn; a shared red gate would
    belong to neither."""
    ledger = _ledger(repo, 'note.txt', 'new\n')
    ledger.record('dlg-2', function='coder',
                  diff=_patch(repo, 'value.py', 'VALUE = 2\n'),
                  files_in_scope=['value.py'], acceptance=GATE)
    first, second = await asyncio.gather(
        apply_delegation(ledger, repo, 'dlg-1'),
        apply_delegation(ledger, repo, 'dlg-2'))
    assert first.accepted, first.detail
    assert second.reason == 'red-gate'
    assert (repo / 'value.py').read_bytes() == b'VALUE = 1\n'


def test_accepted_cannot_be_constructed_without_a_green_gate():
    base = dict(delegation_id='d', status='accepted', reason='applied',
                detail='x', diff_key='k')
    with pytest.raises(ValueError, match='gate'):
        ApplyVerdict(**base)
    with pytest.raises(ValueError, match='gate'):
        ApplyVerdict(**base, gate=CommandEvidence('pytest', 1, '3 failed'))


async def test_a_claimed_tool_the_workdir_lacks_is_unchecked_not_false(
        repo, monkeypatch):
    """A child's sandbox can have a tool the workdir does not. `not found`
    says nothing about the change."""
    ledger = _ledger(repo, 'note.txt', 'new\n', commands=[_ok('mypy', 'Success')])
    git = shutil.which('git')
    assert git is not None
    monkeypatch.setenv('PATH', str(Path(git).parent))
    verdict = await apply_delegation(ledger, repo, 'dlg-1',
                                     may_run=lambda command: True)
    assert verdict.accepted, verdict.detail
    assert [c['verdict'] for c in verdict.claims] == ['not-re-derived']


async def test_a_gate_naming_no_command_runs_nothing_and_proves_nothing(tmp_path):
    """Only a caller that built the gate itself gets here - config and the
    brief both strip - and it crashed reading the evidence of a run that
    never happened instead of saying nothing was proved."""
    report = await rederive(tmp_path, GateChoice('   ', 'project'), '', [],
                            lambda command: True)
    assert not report.ok
    assert report.reason == 'red-gate'
    assert report.gate.exit_code == -1
    assert 'named no command to run' in report.detail
