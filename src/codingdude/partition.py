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
"""Partition derivation and the fan-out quote (R111 DE-4, PRD #4 REQ-7/REQ-8).

Fan-out is taken only over a partition that is disjoint by impact derivation,
or joined by a frozen interface contract — and it is priced before it is
taken (tech design #8 §4.3). Two things follow, and both are refusals:

* a coupled partition is never fanned out. Candidates that import each other
  collapse into ONE unit, and one unit is not a fan-out.
* a fan-out that is not priced cheaper than staying serial is not taken
  (§6, "fan-out theatre": spend as speed).

**Estimates, not measurements.** Every token number is `len(text) // 4` — the
tokenizer-free ratio the design fixes — and every rendering labels it
`estimate`. A quote that pretends to be a measurement is the defect the claim
checker exists for.

**What the derivation can see.** `impact.impact_graph` yields the *direct*
importers of the candidate files, so coupling is transitive over the
candidates themselves and not through third-party files: `a -> x -> b` with
`x` outside the partition reads as two units. The limitation is stated rather
than papered over — a fan-out whose boundary only exists through a file
neither child owns is exactly what `collision_risk='possible'` and the
post-apply unit check (`apply.detect_collision`) are there to catch.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from statistics import median
from typing import Literal

from .config import DelegationConfig
from .context import CHARS_PER_TOKEN
from .delegation import candidate_symbols, find_contract, verify_symbols
from .impact import SOURCE_EXTS, candidate_coupling, impact_graph

Basis = Literal['impact-derivation', 'frozen-contract']
CollisionRisk = Literal['none', 'possible', 'likely']
Verdict = Literal['take', 'serial']

#: CHARS_PER_TOKEN (4) is the tokenizer-free ratio design §4.3 fixes; it is
#: `context.CHARS_PER_TOKEN`, the one constant the budget maths already uses.
#: A serial agent reads a unit's files and then carries them in its window
#: while editing them: the read is paid again on the edit turn.
SERIAL_CONTEXT_FACTOR = 2
#: A child returns an envelope, not the files it read: its return is assumed
#: to cost about what its brief cost.
RETURN_PER_BRIEF = 1
#: The generalist's summary of one returned envelope, in characters.
REENTRY_CHARS_PER_UNIT = 400

#: The label every rendered number carries.
ESTIMATE_NOTE = (
    'chars//4, tokenizer-free: estimates, not measurements (tech design #8 §4.3)'
)

_PATH_TOKEN_RE = re.compile(r'[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+')


@dataclass(frozen=True)
class Unit:
    """One disjoint piece of work: the files one child would own."""

    id: str
    files: tuple[str, ...]
    interface_contract: str | None = None
    contract_source: str | None = None


@dataclass(frozen=True)
class FanoutQuote:
    """What the fan-out is priced at, against staying serial."""

    briefs_tokens: int
    returns_tokens: int
    reentry_tokens: int
    collision_risk: CollisionRisk
    serial_tokens: int
    verdict: Verdict
    reason: str
    #: Children that run at once, and so how many rounds the plan takes.
    max_parallel: int
    waves: int
    #: What the children themselves spend and take. `None` seconds: not known yet.
    children_tokens: int
    children_seconds: int | None
    children_basis: str

    @property
    def children_price(self) -> str:
        """For the person who approves it: the bill the verdict leaves out."""
        price = f'The subagents use about {self.children_tokens:,} tokens'
        if self.children_seconds is None:
            return f'{price}; how long is not known ({self.children_basis}).'
        minutes = max(1, round(self.children_seconds / 60))
        return (f'{price} and {minutes} minute{"s" if minutes > 1 else ""} '
                f'({self.children_basis}).')

    @property
    def fanout_tokens(self) -> int:
        return self.briefs_tokens + self.returns_tokens + self.reentry_tokens


@dataclass(frozen=True)
class PartitionPlan:
    """A partition and its price. `plan_id` is '' until the registry mints one."""

    plan_id: str
    basis: Basis
    units: tuple[Unit, ...]
    quote: FanoutQuote
    refusals: tuple[str, ...] = ()


class PlanRegistry:
    """Run-scoped plans: `plan_id -> PartitionPlan`, in memory.

    No DB: a plan is a decision made seconds before it is used, and a stale
    plan is worse than an absent one (tech design #8 §4.3). Only the most
    recently registered plan is takeable — a newer plan is the one that
    describes the tree the agent is about to act on — and a plan whose verdict
    is `serial` never gets an id at all.
    """

    def __init__(self) -> None:
        self._plans: dict[str, PartitionPlan] = {}
        self._latest = ''
        self._minted = 0

    def register(self, plan: PartitionPlan) -> PartitionPlan:
        """Hand out a `plan_id`, or leave it '' when the plan is not takeable."""
        if plan.quote.verdict != 'take':
            return plan
        self._minted += 1
        plan_id = f'plan-{self._minted}'
        registered = replace(plan, plan_id=plan_id)
        self._plans[plan_id] = registered
        self._latest = plan_id
        return registered

    def get(self, plan_id: str) -> PartitionPlan | None:
        return self._plans.get(plan_id)

    def take(self, plan_id: str, tasks: Sequence[str]) -> tuple[PartitionPlan | None, str]:
        """The plan for `tasks`, or the reason it cannot be taken."""
        plan = self._plans.get(plan_id)
        if plan is None:
            return None, 'unknown-plan'
        if plan_id != self._latest:
            return None, 'stale-plan'
        if len(tasks) != len(plan.units):
            return None, 'task-count-mismatch'
        return plan, ''

    def retire(self, plan_id: str) -> None:
        """A plan is taken once: after that its units have landed or been
        refused, and running it again pays for the same answer."""
        if plan_id == self._latest:
            self._latest = ''


def candidate_files(task: str, workdir: Path) -> list[str]:
    """Files the task text names that exist in the workdir, in task order."""
    root = Path(workdir)
    found: list[str] = []
    for match in _PATH_TOKEN_RE.finditer(task):
        raw = match.group(0).replace('\\', '/').strip('./')
        if raw and raw not in found and (root / raw).is_file():
            found.append(raw)
    return found


def _unit_id(files: Sequence[str], contract: str | None) -> str:
    """Stable across runs: sorted files plus the contract that owns them."""
    seed = '|'.join(sorted(files)) + '|' + (contract or '')
    digest = hashlib.sha1(seed.encode('utf-8'), usedforsecurity=False)
    return 'unit-' + digest.hexdigest()[:8]


def _file_tokens(workdir: Path, files: Sequence[str]) -> int:
    """The estimated tokens of a unit's files: what a child must read."""
    total = 0
    for name in files:
        try:
            total += len(
                (workdir / name).read_text(encoding='utf-8', errors='replace')
            ) // CHARS_PER_TOKEN
        except OSError:
            continue
    return total


def _unit_brief(task: str, unit: Unit) -> str:
    """The brief text one child would be handed for this unit."""
    parts = [task, 'Files in scope: ' + ', '.join(unit.files)]
    if unit.interface_contract:
        parts.append('Frozen interface contract:\n' + unit.interface_contract)
    return '\n'.join(parts)


def _serial_brief(task: str, units: Sequence[Unit]) -> str:
    """The brief text one serial agent would be handed for all of it."""
    files = [name for unit in units for name in unit.files]
    return task + '\n' + 'Files in scope: ' + ', '.join(files)


def _components(candidates: Sequence[str], pairs: set[tuple[str, str]]) -> list[list[str]]:
    """Union-find over the coupling pairs: transitive coupling is one unit."""
    parent = {name: name for name in candidates}

    def find(name: str) -> str:
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    for left, right in pairs:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_left] = root_right

    groups: dict[str, list[str]] = {}
    for name in candidates:
        groups.setdefault(find(name), []).append(name)
    return [sorted(group) for group in groups.values()]


def _shared_dependents(units: Sequence[Unit], edges: Sequence[dict]) -> list[str]:
    """Files outside the partition that more than one unit's change reaches."""
    dependents_of: dict[str, set[str]] = {
        edge.get('path', ''): set(edge.get('dependents', ())) for edge in edges
    }
    owner: dict[str, str] = {}
    shared: set[str] = set()
    for unit in units:
        for name in unit.files:
            for dependent in dependents_of.get(name, ()):
                if dependent in owner and owner[dependent] != unit.id:
                    shared.add(dependent)
                owner.setdefault(dependent, unit.id)
    return sorted(shared)


#: How many earlier children a price looks back on.
_EARLIER = 20


def _children(
    units: int, waves: int, floor: int, earlier: Sequence[Mapping], model: str,
) -> tuple[int, int | None, str]:
    """(tokens, seconds, basis) of the children: the median of what coding
    children on this model took before, else only what they must read.

    Every request sends the whole conversation again, so a child's real bill is
    many times its brief and its files. A median, because one that looped for an
    hour says little about the next.
    """
    past = [row for row in earlier
            if row['brief_kind'] == 'coding' and row['status'] == 'returned'
            and row['model'] == model and row['input_tokens']][-_EARLIER:]
    if not past:
        return floor, None, 'no earlier subagent on this model to go by, so at least that'
    tokens = round(median(
        row['input_tokens'] + (row['output_tokens'] or 0) for row in past)) * units
    timed = [row['seconds'] for row in past if row['seconds']]
    seconds = round(median(timed)) * waves if timed else None
    return tokens, seconds, (
        f'going by {len(past)} earlier subagent{"s" if len(past) > 1 else ""} on this model')


def _priced(
    task: str, units: Sequence[Unit], workdir: Path, basis: Basis, risk: CollisionRisk,
    max_parallel: int, earlier: Sequence[Mapping] = (), model: str = '',
) -> FanoutQuote:
    """Price the fan-out against staying serial (REQ-8).

    `take` needs BOTH a strictly cheaper quote and a collision risk that is
    not `likely` — the two halves of the "fan-out theatre" guard (§6). It weighs
    the generalist's context, which is what a fan-out saves; what the children
    spend and take is priced beside it, for the person who approves.
    """
    briefs = sum(
        len(_unit_brief(task, unit)) // CHARS_PER_TOKEN for unit in units
    )
    returns = RETURN_PER_BRIEF * briefs
    reentry = (REENTRY_CHARS_PER_UNIT // CHARS_PER_TOKEN) * len(units)
    work = sum(_file_tokens(workdir, unit.files) for unit in units)
    serial = (
        len(_serial_brief(task, units)) // CHARS_PER_TOKEN
        + SERIAL_CONTEXT_FACTOR * work
    )
    fanout = briefs + returns + reentry

    verdict: Verdict = 'take'
    if len(units) < 2:
        verdict, reason = 'serial', 'single-unit: one unit is not a fan-out'
    elif risk == 'likely':
        verdict, reason = 'serial', (
            'collision: the boundary between these units is not frozen'
        )
    elif fanout >= serial:
        verdict, reason = 'serial', (
            f'not cheaper: fan-out is {fanout} tokens (estimate) against '
            f'{serial} serial - staying serial'
        )
    else:
        reason = (
            'disjoint by impact derivation and cheaper (estimate)'
            if basis == 'impact-derivation'
            else 'bounded by a frozen interface contract and cheaper (estimate)'
        )
    waves = math.ceil(len(units) / max_parallel)
    children_tokens, children_seconds, children_basis = _children(
        len(units), waves, briefs + SERIAL_CONTEXT_FACTOR * work + returns,
        earlier, model)
    return FanoutQuote(
        briefs_tokens=briefs,
        returns_tokens=returns,
        reentry_tokens=reentry,
        collision_risk=risk,
        serial_tokens=serial,
        verdict=verdict,
        reason=reason,
        max_parallel=max_parallel,
        waves=waves,
        children_tokens=children_tokens,
        children_seconds=children_seconds,
        children_basis=children_basis,
    )


def _by_derivation(
    task: str, candidates: Sequence[str], workdir: Path,
    price: Callable[..., FanoutQuote],
) -> PartitionPlan:
    """Units from the impact graph: coupled candidates collapse into one unit."""
    graph = impact_graph(workdir, list(candidates))
    pairs = set(candidate_coupling(workdir, list(candidates)))
    groups = _components(candidates, pairs)
    units = tuple(
        Unit(id=_unit_id(group, None), files=tuple(group)) for group in sorted(groups)
    )
    shared = _shared_dependents(units, graph['edges'])
    risk: CollisionRisk = 'possible' if shared else 'none'
    refusals: tuple[str, ...] = ()
    if len(units) < 2:
        refusals = (
            'coupled: every candidate imports or is imported by another, so the '
            'partition is one unit and cannot be fanned out',
        )
    elif shared:
        refusals = (f'shared dependents between units: {", ".join(shared)}',)
    return PartitionPlan(
        plan_id='',
        basis='impact-derivation',
        units=units,
        quote=price(task, units, workdir, 'impact-derivation', risk),
        refusals=refusals,
    )


def _by_contract(
    task: str, candidates: Sequence[str], workdir: Path,
    price: Callable[..., FanoutQuote],
) -> PartitionPlan:
    """Units held by a `## Contract` section where derivation cannot reach.

    A non-source candidate has no import edges, so the coupling graph is not
    derivable for it. The only legal fan-out then is one whose units each
    carry a frozen contract; where none does, the verdict is `serial` with
    reason `coupled`. ONE contract covering more than one unit is a `likely`
    collision: both children would be editing against the same interface.
    """
    units: list[Unit] = []
    unheld: list[str] = []
    for name in candidates:
        symbols = verify_symbols(workdir, candidate_symbols(f'{task} {name}'))
        contract, source = find_contract(workdir, symbols)
        if contract is None:
            unheld.append(name)
            continue
        units.append(Unit(
            id=_unit_id([name], contract),
            files=(name,),
            interface_contract=contract,
            contract_source=source,
        ))
    if unheld:
        quoted = ', '.join(f'`{name}`' for name in unheld)
        return PartitionPlan(
            plan_id='',
            basis='frozen-contract',
            units=tuple(units),
            quote=price(task, units, workdir, 'frozen-contract', 'likely'),
            refusals=(f'coupled: no ## Contract section holds the boundary for {quoted}',),
        )
    sources = [unit.contract_source for unit in units]
    shared = len(set(sources)) < len(sources)
    risk: CollisionRisk = 'likely' if shared else 'possible'
    refusals: tuple[str, ...] = ()
    if shared:
        refusals = (
            'one contract covers more than one unit: both children would edit '
            'the same frozen interface',
        )
    return PartitionPlan(
        plan_id='',
        basis='frozen-contract',
        units=tuple(units),
        quote=price(task, units, workdir, 'frozen-contract', risk),
        refusals=refusals,
    )


def plan_partition(
    task: str, files: Sequence[str], *, workdir: Path,
    max_parallel: int = DelegationConfig.max_parallel,
    earlier: Sequence[Mapping] = (), model: str = '',
) -> PartitionPlan:
    """Derive a partition for `files` in `workdir`, and price taking it (REQ-7/REQ-8).

    Returns the plan with `plan_id=''`: minting an id is the registry's job,
    and a plan whose verdict is `serial` must never carry one. `earlier` is
    what past subagents cost (`Database.delegation_outcomes`), `model` the one
    these will run on.
    """
    workdir = Path(workdir)
    price = partial(
        _priced, max_parallel=max_parallel, earlier=earlier, model=model)
    candidates = list(dict.fromkeys(str(name) for name in files))
    if len(candidates) < 2:
        units = tuple(
            Unit(id=_unit_id([name], None), files=(name,)) for name in candidates
        )
        return PartitionPlan(
            plan_id='',
            basis='impact-derivation',
            units=units,
            quote=price(task, units, workdir, 'impact-derivation', 'none'),
            refusals=('single-unit: fewer than two candidate files',),
        )
    derivable = all(Path(name).suffix in SOURCE_EXTS for name in candidates)
    if derivable:
        return _by_derivation(task, candidates, workdir, price)
    return _by_contract(task, candidates, workdir, price)


def quote_payload(quote: FanoutQuote) -> dict:
    """The quote as JSON-safe data, every number labelled an estimate."""
    payload = asdict(quote)
    payload['fanout_tokens'] = quote.fanout_tokens
    payload['estimate'] = ESTIMATE_NOTE
    return payload


def plan_payload(plan: PartitionPlan) -> dict:
    """The whole plan as JSON-safe data."""
    return {
        'plan_id': plan.plan_id,
        'basis': plan.basis,
        'units': [asdict(unit) for unit in plan.units],
        'quote': quote_payload(plan.quote),
        'refusals': list(plan.refusals),
    }


def render_plan(plan: PartitionPlan) -> str:
    """The plan the `plan_fanout` tool returns: JSON, estimates labelled."""
    return json.dumps(plan_payload(plan), indent=2)
