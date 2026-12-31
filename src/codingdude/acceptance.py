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
"""Acceptance is re-derivation, not belief (R111 DE-6, PRD #4 REQ-4).

A returned change arrives with claims about itself. This module turns them into
evidence or says that it did not: it picks the one gate command, runs it in the
workdir after the change has been applied, re-runs what the return claimed
where that is safe, and compares. `apply.apply_delegation` cannot answer
`accepted` without the `CommandEvidence` produced here.

**What may be re-run.** A claimed command is text written by a child model, and
re-running it happens in the main workdir. `--yolo` approves every command, so
the approval policy alone would let a claimed `git push` push. A claim is
executed only when it is a plain verification command (`is_verification_command`)
AND the caller's policy allows it; everything else is `not-re-derived` and says
so in the verdict.

**What is compared.** Exit codes, never output text: two runs of one suite
print different timings (tech design #8 §4.6).
"""

import json
import logging
import os
import re
import shutil
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple

from .config import load_project_config
from .delegation_result import CommandEvidence, collapse
from .sandbox import _venv_bin
from .tools import run_captured, scrubbed_env, shell_argv

#: How many commands one application may re-run, the gate included (PRD Q6).
REDERIVATION_CAP = 3
#: How long one of them may take.
GATE_TIMEOUT_SECONDS = 900

GateSource = Literal['project', 'brief', 'default']
ClaimVerdict = Literal['agrees', 'contradicts', 'not-re-derived']


class GateChoice(NamedTuple):
    """The gate command, and who chose it."""

    command: str
    source: GateSource


@dataclass(frozen=True)
class AcceptanceReport:
    """What the re-run showed. `ok` is false on a red gate or a false claim."""

    ok: bool
    reason: Literal['applied', 'red-gate', 'unverified-claim']
    detail: str
    gate: CommandEvidence
    claims: list[dict] = field(default_factory=list)


def _same(command: str) -> str:
    """A command's identity: whitespace never makes it a different one."""
    return ' '.join(command.split())


def resolve_gate_command(workdir: Path, acceptance: str = '') -> GateChoice | None:
    """The command that decides acceptance, or None when there is not one.

    `[fleet].gate` in the project's `.codingdude.toml` first (ticket #483: the
    project outranks a brief the main agent wrote), then the brief's
    `acceptance`, then the project's own convention.
    """
    try:
        declared = load_project_config(workdir).get('fleet_gate', '')
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logging.getLogger(__name__).warning(
            '.codingdude.toml is unreadable (%s); no project gate', exc)
        declared = ''
    if declared:
        return GateChoice(declared, 'project')
    if acceptance.strip():
        return GateChoice(acceptance.strip(), 'brief')
    if os.name == 'nt' and (workdir / 'gates.bat').is_file():
        return GateChoice('.\\gates.bat', 'default')
    if (workdir / 'pyproject.toml').is_file():
        return GateChoice('uv run pytest -q', 'default')
    if _has_npm_test(workdir):
        return GateChoice('npm test', 'default')
    return None


def _has_npm_test(workdir: Path) -> bool:
    try:
        package = json.loads(
            (workdir / 'package.json').read_text(encoding='utf-8'))
        return bool(package['scripts']['test'])
    except (OSError, ValueError, KeyError, TypeError):
        return False


_CHECK_RE = re.compile(
    r'(?:uv run )?'
    r'(?:(?:\S*[\\/])?python[\d.]*(?:\.exe)? -m )?'
    r'(?:pytest|mypy|pyright|ruff check|unittest|tsc|eslint|vitest run)(?: |$)'
    r'|npm (?:test|run (?:test|lint|typecheck|build))(?: |$)'
    r'|cargo (?:test|check|clippy)(?: |$)'
    r'|go (?:test|vet)(?: |$)'
    r'|dotnet test(?: |$)'
)
#: Anything a shell would read as more than one plain command, and the
#: ellipsis the envelope leaves on a command it had to cut short.
_NOT_PLAIN_RE = re.compile(r'[;&|<>`$%^\r\n…]')
_REWRITES_RE = re.compile(r' (?:--fix\S*|--unsafe-fixes|--write|-u|--update\S*)(?= |$)')


def is_verification_command(command: str) -> bool:
    """Is this one plain test, lint or type-check command that only reads?"""
    return bool(
        not _NOT_PLAIN_RE.search(command)
        and _CHECK_RE.match(_same(command))
        and not _REWRITES_RE.search(_same(command))
    )


def _last_claims(claimed: Sequence[CommandEvidence]) -> list[CommandEvidence]:
    """One claim per command: a child that went red then green claims green."""
    last: dict[str, CommandEvidence] = {}
    for claim in claimed:
        last[_same(claim.command)] = claim
    return list(last.values())


def rederivation_set(
    gate: str, acceptance: str, claimed: Sequence[CommandEvidence],
) -> list[str]:
    """What to re-run: the gate, the brief's acceptance, then claimed greens."""
    wanted = [gate, acceptance]
    wanted += [c.command for c in _last_claims(claimed) if c.exit_code == 0]
    chosen = dict.fromkeys(_same(command) for command in wanted if command.strip())
    return list(chosen)[:REDERIVATION_CAP]


def _key_line(stdout: str, stderr: str) -> str:
    """The last thing the command said - where a runner puts its summary."""
    for stream in (stdout, stderr):
        lines = [line for line in stream.splitlines() if line.strip()]
        if lines:
            return collapse(lines[-1], 200)
    return ''


def _command_env(workdir: Path) -> dict[str, str]:
    """The scrubbed environment, with the workdir's own `.venv` leading PATH as
    a sandbox's does for the child, so `pytest` is the project's on both sides."""
    env = scrubbed_env()
    venv_bin = _venv_bin(workdir)
    if venv_bin.is_dir():
        key = next((k for k in env if k.lower() == 'path'), 'PATH')
        env[key] = f'{venv_bin}{os.pathsep}{env.get(key, "")}'
    return env


def _can_start(workdir: Path, command: str) -> bool:
    """Does the workdir have the program at all? Without it a re-run would
    report `not found`, which says nothing about the change."""
    env = _command_env(workdir)
    path = next((v for k, v in env.items() if k.lower() == 'path'), '')
    return shutil.which(command.split()[0], path=path) is not None


async def run_gate(
    workdir: Path, command: str, timeout: int = GATE_TIMEOUT_SECONDS,
) -> CommandEvidence:
    """Run one command in the workdir and report what it really did.

    In the shell the child ran it in, or a claim that was true there could be
    contradicted here by quoting alone.
    """
    captured = await run_captured(
        shell_argv(command), cwd=workdir, timeout=timeout,
        env=_command_env(workdir))
    if captured is None:
        return CommandEvidence(command, -1, f'timed out after {timeout}s')
    return CommandEvidence(
        command, captured.code, _key_line(captured.stdout, captured.stderr))


def compare_claims(
    claimed: Sequence[CommandEvidence], rederived: Sequence[CommandEvidence],
) -> list[dict]:
    """Each claim against the re-run: agrees, contradicts or not-re-derived.

    Only a claim of success can be contradicted. A child that reports a failure
    has not asked to be believed, and its sandbox may lack what the workdir has.
    """
    reran = {_same(e.command): e for e in rederived}
    rows = []
    for claim in _last_claims(claimed):
        evidence = reran.get(_same(claim.command))
        verdict: ClaimVerdict = 'not-re-derived'
        if evidence is not None and claim.exit_code == 0:
            verdict = 'agrees' if evidence.exit_code == 0 else 'contradicts'
        rows.append({
            'command': claim.command,
            'claimed': claim.key_output_line or f'exit {claim.exit_code}',
            'claimed_exit': claim.exit_code,
            'rederived': (
                '' if evidence is None
                else evidence.key_output_line or f'exit {evidence.exit_code}'),
            'verdict': verdict,
        })
    return rows


def render_claim(row: dict) -> str:
    """One claim, with what the re-run said about it."""
    text = f"{row['command']}: claimed \"{row['claimed']}\""
    if row['rederived']:
        text += f", re-run said \"{row['rederived']}\""
    return f"{text} -> {row['verdict']}"


async def rederive(
    workdir: Path,
    gate: GateChoice,
    acceptance: str,
    claimed: Sequence[CommandEvidence],
    may_run: Callable[[str], bool],
) -> AcceptanceReport:
    """Run the gate and the claims in `workdir`, and say whether they hold.

    The gate and the brief's acceptance were cleared by the caller before the
    change was applied; `may_run` answers for the claimed commands only. The
    first red among the cleared ones ends it: nothing after it could turn the
    verdict, and each run may cost minutes.
    """
    cleared = {_same(gate.command), _same(acceptance)}
    ran: list[CommandEvidence] = []
    red: CommandEvidence | None = None
    for command in rederivation_set(gate.command, acceptance, claimed):
        if command not in cleared and not (
                is_verification_command(command) and may_run(command)
                and _can_start(workdir, command)):
            continue
        evidence = await run_gate(workdir, command)
        ran.append(evidence)
        if command in cleared and evidence.exit_code != 0:
            red = evidence
            break
    claims = compare_claims(claimed, ran)
    if not ran:
        # Nothing could be run at all - a blank gate command. There is no
        # evidence, so nothing is accepted, and no `ran[0]` to read either.
        return AcceptanceReport(
            False, 'red-gate',
            f'gate `{gate.command}` named no command to run: nothing proved '
            'this change', CommandEvidence(gate.command, -1, 'not run'), claims)
    false = [render_claim(c) for c in claims if c['verdict'] == 'contradicts']
    if red is not None:
        detail = (f'gate `{red.command}` exited {red.exit_code}: '
                  f'{red.key_output_line or "(no output)"}')
        if false:
            detail += '; contradicted claim: ' + '; '.join(false)
        return AcceptanceReport(False, 'red-gate', detail, red, claims)
    if false:
        return AcceptanceReport(
            False, 'unverified-claim',
            'contradicted claim: ' + '; '.join(false), ran[0], claims)
    return AcceptanceReport(
        True, 'applied',
        f'gate `{gate.command}` ({gate.source}) exited 0', ran[0], claims)
