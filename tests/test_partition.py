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
"""R111 DE-4 (#481): the partition derivation and the fan-out quote.

Fan-out is taken only over a partition that is disjoint by impact derivation
or joined by a frozen interface contract, and it is priced before it is taken
(tech design #8 §4.3, §6 "fan-out theatre"). The seams are the ticket's own
list: `plan_partition`, the `PlanRegistry` refusals, and the read-only
`plan_fanout` tool.
"""

import json
from pathlib import Path

from codingdude.partition import (
    PlanRegistry,
    plan_partition,
    render_plan,
)

_PAD = 'x = 1\n' * 200


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _disjoint_repo(tmp_path: Path) -> Path:
    """Two modules that import nothing and are imported by nothing."""
    workdir = tmp_path / 'repo'
    _write(workdir / 'src' / 'alpha.py', _PAD + 'def alpha():\n    return 1\n')
    _write(workdir / 'src' / 'beta.py', _PAD + 'def beta():\n    return 2\n')
    return workdir


def _coupled_repo(tmp_path: Path) -> Path:
    """beta imports alpha, so a change to either can move the other."""
    workdir = tmp_path / 'repo'
    _write(workdir / 'src' / 'alpha.py', _PAD + 'def shared():\n    return 1\n')
    _write(workdir / 'src' / 'beta.py',
           'from .alpha import shared\n\n' + _PAD)
    return workdir


def _contract_repo(tmp_path: Path, *, same_contract: bool) -> Path:
    """Two non-derivable files (.md) held by `## Contract` sections.

    The contract must name a symbol the unit carries, which is how
    `delegation.find_contract` binds a section to a unit's files.
    """
    workdir = tmp_path / 'repo'
    _write(workdir / 'docs' / 'alpha.md', '# Alpha\n\n' + 'alpha prose. ' * 200)
    _write(workdir / 'docs' / 'beta.md', '# Beta\n\n' + 'beta prose. ' * 200)
    if same_contract:
        _write(workdir / 'docs' / 'specs' / 'shared.md',
               '## Contract\n\nalpha and beta are frozen together.\n')
    else:
        _write(workdir / 'docs' / 'specs' / 'a.md',
               '## Contract\n\nalpha is frozen here.\n')
        _write(workdir / 'docs' / 'specs' / 'b.md',
               '## Contract\n\nbeta is frozen here.\n')
    return workdir


def test_two_disjoint_files_are_two_units_and_the_quote_takes(tmp_path):
    workdir = _disjoint_repo(tmp_path)

    plan = plan_partition('change alpha and beta', ['src/alpha.py', 'src/beta.py'],
                          workdir=workdir)

    assert plan.basis == 'impact-derivation'
    assert len(plan.units) == 2
    assert sorted(f for u in plan.units for f in u.files) == ['src/alpha.py', 'src/beta.py']
    assert all(u.interface_contract is None for u in plan.units)
    assert plan.quote.verdict == 'take'
    assert plan.quote.collision_risk == 'none'
    assert len({u.id for u in plan.units}) == 2


def test_two_files_sharing_a_symbol_are_one_unit_and_serial(tmp_path):
    workdir = _coupled_repo(tmp_path)

    plan = plan_partition('change shared', ['src/alpha.py', 'src/beta.py'],
                          workdir=workdir)

    assert plan.basis == 'impact-derivation'
    assert len(plan.units) == 1
    assert sorted(plan.units[0].files) == ['src/alpha.py', 'src/beta.py']
    assert plan.quote.verdict == 'serial'
    assert plan.refusals and 'coupled' in plan.refusals[0]


def test_a_frozen_contract_holds_a_boundary_derivation_cannot(tmp_path):
    workdir = _contract_repo(tmp_path, same_contract=False)

    plan = plan_partition('change the docs', ['docs/alpha.md', 'docs/beta.md'],
                          workdir=workdir)

    assert plan.basis == 'frozen-contract'
    assert len(plan.units) == 2
    assert all(u.interface_contract for u in plan.units)
    assert all(u.contract_source for u in plan.units)
    assert plan.quote.collision_risk == 'possible'
    assert plan.quote.verdict == 'take'


def test_one_contract_covering_both_units_is_a_likely_collision(tmp_path):
    workdir = _contract_repo(tmp_path, same_contract=True)

    plan = plan_partition('change the docs', ['docs/alpha.md', 'docs/beta.md'],
                          workdir=workdir)

    assert len(plan.units) == 2
    assert plan.quote.collision_risk == 'likely'
    assert plan.quote.verdict == 'serial'
    assert 'collision' in plan.quote.reason


def test_take_requires_a_strictly_cheaper_quote(tmp_path):
    workdir = _disjoint_repo(tmp_path)
    # A task long enough that telling it to two children costs more than the
    # serial agent's accumulated context saves.
    task = ('rewrite the thing ' + 'detail ' * 4000).strip()

    plan = plan_partition(task, ['src/alpha.py', 'src/beta.py'], workdir=workdir)

    assert plan.quote.verdict == 'serial'
    assert plan.quote.briefs_tokens * 2 > plan.quote.serial_tokens
    assert 'cheaper' in plan.quote.reason


def test_the_plan_text_labels_every_token_number_an_estimate(tmp_path):
    workdir = _disjoint_repo(tmp_path)
    plan = plan_partition('change alpha and beta', ['src/alpha.py', 'src/beta.py'],
                          workdir=workdir)

    payload = json.loads(render_plan(plan))

    assert payload['quote']['verdict'] == 'take'
    assert 'estimate' in payload['quote']['estimate']


def test_the_registry_refuses_an_unknown_plan_id(tmp_path):
    registry = PlanRegistry()

    plan, reason = registry.take('plan-does-not-exist', ['a', 'b'])

    assert plan is None
    assert reason == 'unknown-plan'


def test_the_registry_refuses_a_stale_plan(tmp_path):
    workdir = _disjoint_repo(tmp_path)
    registry = PlanRegistry()
    first = registry.register(
        plan_partition('change alpha and beta', ['src/alpha.py', 'src/beta.py'],
                       workdir=workdir))
    registry.register(
        plan_partition('change alpha and beta again', ['src/alpha.py', 'src/beta.py'],
                       workdir=workdir))

    plan, reason = registry.take(first.plan_id, ['a', 'b'])

    assert plan is None
    assert reason == 'stale-plan'


def test_the_registry_refuses_a_task_count_mismatch(tmp_path):
    workdir = _disjoint_repo(tmp_path)
    registry = PlanRegistry()
    registered = registry.register(
        plan_partition('change alpha and beta', ['src/alpha.py', 'src/beta.py'],
                       workdir=workdir))

    plan, reason = registry.take(registered.plan_id, ['only one task'])

    assert plan is None
    assert reason == 'task-count-mismatch'


def test_the_registry_hands_out_a_plan_id_only_for_a_takeable_plan(tmp_path):
    workdir = _coupled_repo(tmp_path)
    registry = PlanRegistry()

    serial = registry.register(
        plan_partition('change shared', ['src/alpha.py', 'src/beta.py'],
                       workdir=workdir))

    assert serial.plan_id == ''
    assert registry.take('', ['a']) == (None, 'unknown-plan')


async def test_plan_fanout_returns_the_plan_json_and_mints_a_plan_id(tmp_path):
    from codingdude.tools import build_delegation_toolset

    workdir = _disjoint_repo(tmp_path)
    events: list[dict] = []
    toolset = build_delegation_toolset(
        workdir, subagent_model=None, emitter=events.append)
    tool = toolset.tools['plan_fanout']

    assert set(tool.function_schema.json_schema['properties']) == {'task', 'files'}
    result = await tool.function('change alpha and beta',
                                 ['src/alpha.py', 'src/beta.py'])

    payload = json.loads(result[result.index('{'):])
    assert payload['plan_id'].startswith('plan-')
    assert payload['quote']['verdict'] == 'take'
    assert [e['type'] for e in events] == ['FANOUT_PLANNED']
    assert events[-1]['plan_id'] == payload['plan_id']
    assert events[-1]['quote']['verdict'] == 'take'


async def test_plan_fanout_mints_no_plan_id_when_the_verdict_is_serial(tmp_path):
    from codingdude.tools import build_delegation_toolset

    workdir = _coupled_repo(tmp_path)
    events: list[dict] = []
    toolset = build_delegation_toolset(
        workdir, subagent_model=None, emitter=events.append)
    tool = toolset.tools['plan_fanout']

    result = await tool.function('change shared',
                                 ['src/alpha.py', 'src/beta.py'])

    payload = json.loads(result[result.index('{'):])
    assert payload['plan_id'] == ''
    assert payload['quote']['verdict'] == 'serial'
    assert events[-1]['plan_id'] == ''
