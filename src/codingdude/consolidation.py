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
"""Consolidation: N returns become one change (R111 DE-7, PRD #4 REQ-5, 6, 10).

Returns land one at a time, each followed by the gate, so a red tree is
attributable to exactly one of them. The human gets one artifact whatever N is:
one rationale, one evidence bundle, one price. The diffs are left out of it on
purpose - they are in the tree, and N diffs in the generalist's window is the
cost fan-out was meant to avoid (PRD Q1).
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .acceptance import GateChoice, render_claim
from .apply import (
    ApplyVerdict,
    author_for,
    detect_collision,
    diff_key,
    touched_units,
)
from .delegation_result import DelegationResult, collapse, patch_files
from .load_check import import_problems, listed, new_problems
from .partition import ESTIMATE_NOTE, PartitionPlan

#: What to do about a collision. Merging is not among the options (ADR #201).
REPARTITION = ('Nothing was merged. Call plan_fanout again with a boundary that '
               'gives this code to one specialist, then delegate it again.')


#: Where live models put a finding's text, the documented key first.
_NOTE_KEYS = ('note', 'description', 'verdict_detail', 'expected', 'message', 'type')


@dataclass(frozen=True)
class Return:
    """One child's answer to one task of the plan."""

    task: str
    result: DelegationResult

    @property
    def id(self) -> str:
        return self.result.delegation_id

    @property
    def title(self) -> str:
        """What it says it did, or what it was asked when it said nothing."""
        if self.result.status == 'returned':
            return self.result.claim
        return collapse(self.task, 120)


@dataclass(frozen=True)
class ConsolidationSummary:
    """The whole fan-out as one change, with the chain of verdicts behind it."""

    plan: PartitionPlan
    gate: GateChoice
    returns: tuple[Return, ...]
    #: By delegation id, in the order they were decided. A child that never
    #: returned has none: there was nothing to decide.
    verdicts: Mapping[str, ApplyVerdict]
    #: The independent grader's record (DE-8); None until something graded it.
    grade: dict | None = None
    #: What no longer loads now that everything has landed. Usually a file no
    #: specialist was given, so no single change is taken back out for it.
    load_problems: tuple[str, ...] = ()

    @property
    def assembled_diff(self) -> str:
        return ''.join(r.result.diff for r in self.landed)

    @property
    def accepted(self) -> bool:
        """Something landed, it loads, and something that did not build it said
        PASS."""
        return (bool(self.landed) and not self.load_problems
                and (self.grade or {}).get('verdict') == 'PASS')

    @property
    def landed(self) -> list[Return]:
        return [r for r in self.returns
                if r.id in self.verdicts and self.verdicts[r.id].accepted]

    def render_markdown(self, graded: bool = True) -> str:
        """The one artifact. `graded=False` is the copy the grader reads."""
        landed = self.landed
        missing = [r for r in self.returns if r not in landed]
        lines = [
            f'# Consolidated change ({self.plan.plan_id})',
            f'{len(landed)} of {len(self.returns)} changes landed in the '
            'workdir, uncommitted.',
            f'Why it was split: {self.plan.quote.reason}.',
            '',
        ]
        if graded:
            lines += [*self._grade(), '']
        lines += ['## What changed']
        lines += [f'- {r.title} - {", ".join(self.verdicts[r.id].files_touched)} '
                  f'({self.verdicts[r.id].author}, {r.id})' for r in landed]
        lines += [] if landed else ['- nothing']
        lines += ['', '## Evidence',
                  f'Gate, run here after every change: `{self.gate.command}` '
                  f'({self.gate.source})']
        for r in landed:
            verdict = self.verdicts[r.id]
            assert verdict.gate is not None     # ApplyVerdict's own invariant
            lines.append(f'- after {r.id}: exit {verdict.gate.exit_code} '
                         f'({verdict.gate.key_output_line})')
            lines += [f'  - claim {render_claim(row)}' for row in verdict.claims]
            lines += [f'  - not done, it says: {gap}'
                      for gap in r.result.could_not_do]
        if self.load_problems:
            lines += ['', '## No longer loads', listed(list(self.load_problems))]
        if missing:
            lines += ['', '## Not landed']
            lines += [self._missing(r) for r in missing]
        lines += ['', '## Cost', self._cost()]
        return '\n'.join(lines)

    def _grade(self) -> list[str]:
        if not self.landed:
            return ['NOT ACCEPTED: nothing landed.']
        if self.load_problems:
            graded = [f'The grader said {self.grade["verdict"]}: '
                      f'{self.grade["summary"]}'] if self.grade else []
            return ['NOT ACCEPTED: after these changes some files no longer load. '
                    'Repair them yourself now: see "No longer loads".',
                    *graded, *self._findings()]
        if self.grade is None:
            return ['NOT ACCEPTED: not graded, no grader is configured. Have the '
                    'change reviewed before relying on it.']
        said = self.grade['summary']
        if self.accepted:
            if len(self.landed) < len(self.returns):
                return [f'ACCEPTED IN PART ({len(self.landed)} of '
                        f'{len(self.returns)}) by an independent grader: {said}',
                        'The rest is still to do: see "Not landed".']
            return [f'ACCEPTED by an independent grader: {said}']
        lines = [f'NOT ACCEPTED (grading-refused): {said}',
                 'The change is still in the tree. Fix what is named here, or '
                 'revert it; do not report it as done.']
        return lines + self._findings()

    def _findings(self) -> list[str]:
        lines = []
        for finding in (self.grade or {}).get('findings', []):
            where = ':'.join(
                str(finding[key]) for key in ('file', 'symbol') if finding.get(key))
            note = next((finding[key] for key in _NOTE_KEYS if finding.get(key)), '')
            lines.append(f'- {where or "(no file named)"} '
                         f'[{finding.get("severity", "?")}] {note}')
        return lines

    def _missing(self, r: Return) -> str:
        verdict = self.verdicts.get(r.id)
        if verdict is None:
            return f'- {r.title} ({r.id}): {r.result.status}: {r.result.reason}'
        text = f'- {r.title} ({r.id}): {verdict.reason}: {verdict.detail}'
        if verdict.reason == 'partition-collision':
            text += f'. {REPARTITION}'
        elif verdict.gate is not None and not verdict.rolled_back:
            text += '. The change is still in the tree'
        return text

    def _cost(self) -> str:
        def total(key: str) -> int:
            return sum(int(r.result.spend.get(key) or 0) for r in self.returns)

        spent = total('input_tokens') + total('output_tokens')
        return (f'{total("requests")} requests, {spent} tokens spent; the quote '
                f'was {self.plan.quote.fanout_tokens} against '
                f'{self.plan.quote.serial_tokens} serial ({ESTIMATE_NOTE})')


def _collisions(
    returns: Sequence[Return], workdir: Path,
) -> dict[str, ApplyVerdict]:
    """Refusals for every return that claims a unit another return claims.

    Decided over the untouched tree, before anything lands: with one of the two
    already applied, "neither" would no longer be available.
    """
    units = {r.id: touched_units(r.result.diff, workdir) for r in returns}
    refused: dict[str, ApplyVerdict] = {}
    for r in returns:
        others = {unit: other for other, claimed in units.items()
                  if other != r.id for unit in claimed}
        report = detect_collision(r.id, units[r.id], others)
        if report is None:
            continue
        refused[r.id] = ApplyVerdict(
            delegation_id=r.id, status='refused', reason='partition-collision',
            detail=(f'{report.unit} is claimed by {r.id} and by '
                    f'{", ".join(report.holders)}: neither was applied'),
            diff_key=diff_key(r.result.diff),
            files_touched=patch_files(r.result.diff),
            units=units[r.id],
            author=author_for(r.result.function),
        )
    return refused


async def consolidate(
    plan: PartitionPlan,
    returns: Sequence[Return],
    workdir: Path,
    gate: GateChoice,
    land: Callable[[str], Awaitable[ApplyVerdict]],
    refused: Callable[[ApplyVerdict], None],
) -> ConsolidationSummary:
    """Apply one, gate, apply the next, in plan order (REQ-5).

    `land` applies one delegation and runs its gate; a refused one has already
    been taken back out when it answers, so the next starts from the last green
    tree. `refused` hears of the collisions, which never reach `land`.
    """
    before = await asyncio.to_thread(import_problems, workdir)
    came_back = [r for r in returns if r.result.status == 'returned']
    verdicts = _collisions(came_back, workdir)
    for verdict in verdicts.values():
        refused(verdict)
    for r in came_back:
        if r.id not in verdicts:
            verdicts[r.id] = await land(r.id)
    after = await asyncio.to_thread(import_problems, workdir)
    return ConsolidationSummary(plan, gate, tuple(returns), verdicts,
                                load_problems=tuple(new_problems(before, after)))
