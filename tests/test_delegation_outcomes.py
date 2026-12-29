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
"""What became of every delegation, and why (R111 DE-9, #486, REQ-11 + REQ-14)."""

from types import SimpleNamespace

import pytest
from fleet import PY, Fleet, child_model, make_repo, set_to
from helpers import scripted
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.usage import UsageLimits

from codingdude.apply import ApplyReason
from codingdude.approvals import ApprovalPolicy
from codingdude.config import DelegationConfig, load_config
from codingdude.db import Database
from codingdude.outcomes import REFUSAL_REASONS, refusal_reason
from codingdude.partition import plan_partition, quote_payload
from codingdude.tools import build_delegation_toolset


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path)


@pytest.fixture
def db(tmp_path):
    return Database.connect(tmp_path / 'home')


def _fleet(repo, db, **kw) -> Fleet:
    return Fleet(repo, db=db, session=db.create_session(repo), **kw)


# --- the closed set ---------------------------------------------------------


def test_the_refusal_set_is_closed_and_every_apply_reason_is_in_it():
    from typing import get_args

    assert set(REFUSAL_REASONS) == {
        'depth', 'unscoped-brief', 'collision', 'forbidden-path',
        'scope-violation', 'evidence-mismatch', 'budget-exhausted', 'red-gate'}
    for reason in set(get_args(ApplyReason)) - {'applied'}:
        assert refusal_reason(reason) in REFUSAL_REASONS


async def _depth(repo, db):
    events: list[dict] = []
    tools = build_delegation_toolset(
        repo, child_model(), approvals=ApprovalPolicy(yolo=True),
        emitter=events.append, depth=1).tools
    await tools['delegate'].function(SimpleNamespace(), 'x')
    return events


async def _unscoped(repo, db):
    fleet = _fleet(repo, db)
    await fleet.tools['delegate'].function(fleet.ctx, 'x', write=True)
    return fleet.events


async def _budget(repo, db):
    fleet = _fleet(repo, db, limits=UsageLimits(request_limit=1))
    with pytest.raises(ModelRetry):
        await fleet.run(await fleet.plan('alpha', 'beta'),
                        [set_to('alpha', 2), set_to('beta', 3)])
    return fleet.events


def _fanout(first: str, second: str):
    async def run(repo, db):
        fleet = _fleet(repo, db)
        await fleet.run(await fleet.plan('alpha', 'beta'), [first, second])
        return fleet.events
    return run


def _single(task: str, **brief):
    async def run(repo, db):
        fleet = _fleet(repo, db)
        await fleet.tools['delegate'].function(
            fleet.ctx, task, write=True, **brief)
        done = fleet.of('DELEGATION_COMPLETED')[0]['delegation_id']
        await fleet.tools['apply_delegation'].function(done)
        return fleet.events
    return run


STRAY = set_to('beta', 3) + f'\nRUN: {PY} edit.py src/alpha.py 7'


@pytest.mark.parametrize(('scenario', 'event', 'reason'), [
    (_depth, 'DELEGATION_REFUSED', 'depth'),
    (_unscoped, 'DELEGATION_REFUSED', 'unscoped-brief'),
    (_budget, 'DELEGATION_REFUSED', 'budget-exhausted'),
    (_fanout(set_to('alpha', 2), STRAY), 'APPLY_REFUSED', 'collision'),
    (_fanout(set_to('alpha', 99), set_to('beta', 3)), 'APPLY_REFUSED', 'red-gate'),
    (_single(set_to('alpha', 2), files_in_scope=['src'],
             forbidden=['src/alpha.py']), 'APPLY_REFUSED', 'forbidden-path'),
    (_single(set_to('alpha', 2), files_in_scope=['src/beta.py']),
     'APPLY_REFUSED', 'scope-violation'),
    (_single('DO nothing at all', files_in_scope=['src/beta.py']),
     'APPLY_REFUSED', 'evidence-mismatch'),
], ids=lambda v: v if isinstance(v, str) else '')
async def test_every_reason_is_reachable_and_attributed(
        repo, db, scenario, event, reason):
    events = await scenario(repo, db)
    refused = [e for e in events if e['type'] == event]
    assert reason in [e['reason'] for e in refused]
    for e in refused:
        assert e['reason'] in REFUSAL_REASONS
        if event == 'APPLY_REFUSED':
            assert e['delegation_id'].startswith('dlg-') and e['detail']


# --- outcomes ---------------------------------------------------------------


async def test_each_delegation_records_its_profile_model_and_fate(repo, db):
    from dataclasses import replace

    from codingdude.config import FunctionModelConfig

    config = load_config()
    config = replace(config, models=replace(
        config.models, functions={'coder': FunctionModelConfig(model='stub:coder')}))
    fleet = _fleet(repo, db)
    fleet.tools = build_delegation_toolset(
        repo, None, approvals=ApprovalPolicy(yolo=True), db=db,
        session_id=fleet.session, emitter=fleet.events.append,
        config=config,
        model_resolver=lambda name: child_model()).tools
    await fleet.run(await fleet.plan('alpha', 'beta'),
                    [set_to('alpha', 2), set_to('beta', 99)], function='coder')
    good, bad = sorted(db.delegation_outcomes(session_id=fleet.session),
                       key=lambda r: r['verdict'])
    assert (good['function'], good['model']) == ('coder', 'scripted')
    assert (good['brief_kind'], good['status']) == ('coding', 'returned')
    assert (good['verdict'], good['survived']) == ('applied', 1)
    assert (bad['verdict'], bad['survived']) == ('red-gate', 0)
    assert good['requests'] == 2


async def test_research_never_applied_has_no_verdict(repo, db):
    fleet = _fleet(repo, db)
    await fleet.tools['delegate'].function(fleet.ctx, 'DO read')
    (row,) = db.delegation_outcomes()
    assert row['brief_kind'] == 'research'
    assert row['verdict'] is None and row['survived'] is None


async def test_a_child_that_died_or_ran_out_is_an_outcome_too(repo, db):
    fleet = _fleet(repo, db, max_requests=1)
    await fleet.run(await fleet.plan('alpha', 'beta'),
                    ['DO EXPLODE', set_to('beta', 3)])
    assert sorted(r['status'] for r in db.delegation_outcomes()) == [
        'aborted', 'budget']


async def test_a_real_run_ties_the_outcome_to_its_run_and_attempt(db, workdir):
    from codingdude.engine import Engine
    from codingdude.execution import ExecutionStore

    session = db.create_session(workdir)
    attempt = ExecutionStore(db, str(workdir)).claim(1, session)['id']

    def main(messages, info):
        if any(isinstance(p, ToolCallPart) for m in messages for p in m.parts):
            return ModelResponse(parts=[TextPart(content='done')])
        return ModelResponse(parts=[ToolCallPart(
            tool_name='delegate', args={'task': 'DO look around'})])

    await Engine(config=load_config(), db=db).run(
        prompt='go', workdir=workdir, session_id=session, model=scripted(main),
        subagent_model=child_model(), run_id='run-7', telemetry=False)
    (row,) = db.delegation_outcomes()
    assert (row['run_id'], row['attempt_id']) == ('run-7', attempt)


async def test_a_single_delegation_that_dies_is_recorded_before_it_raises(repo, db):
    fleet = _fleet(repo, db)
    with pytest.raises(RuntimeError):
        await fleet.tools['delegate'].function(fleet.ctx, 'DO EXPLODE')
    (row,) = db.delegation_outcomes()
    assert row['status'] == 'aborted'


def _outcome(db, session, n, function, survived, **kw):
    db.record_delegation_outcome(
        session, delegation_id=f'dlg-{n}', function=function, model='gemma',
        brief_kind='coding', status='returned', **kw)
    if survived is not None:
        db.record_delegation_verdict(
            f'dlg-{n}', 'applied' if survived else 'red-gate', survived)


def test_three_rejections_in_a_row_are_visible_as_a_pattern(db, workdir):
    session = db.create_session(workdir)
    fates = [('coder', True), ('coder', False), ('debugger', True),
             ('coder', False), ('coder', None), ('coder', False)]
    for n, (function, survived) in enumerate(fates):
        _outcome(db, session, n, function, survived)
    coder, debugger = db.delegation_track_record()
    assert (coder['function'], coder['model']) == ('coder', 'gemma')
    assert (coder['decided'], coder['survived']) == (4, 1)
    assert coder['rejected_in_a_row'] == 3
    assert (debugger['decided'], debugger['rejected_in_a_row']) == (1, 0)


async def test_a_failing_profile_is_named_where_the_agent_reads_it(repo, db):
    fleet = _fleet(repo, db)
    for n in range(2):
        db.record_delegation_outcome(
            fleet.session, delegation_id=f'dlg-old{n}', function=None,
            model='scripted', brief_kind='coding', status='returned')
        db.record_delegation_verdict(f'dlg-old{n}', 'red-gate', False)
    first = await fleet.run(await fleet.plan('alpha', 'beta'),
                            [set_to('alpha', 99), set_to('beta', 99)])
    assert 'last 4 returns in a row were refused' in first and 'scripted' in first
    second = await fleet.run(await fleet.plan('alpha', 'beta'),
                             [set_to('alpha', 2), set_to('beta', 3)])
    assert 'in a row were refused' not in second


def test_outcomes_leave_the_usage_table_and_its_queries_alone(db, workdir):
    session = db.create_session(workdir)
    db.record_usage(session, model='m', requests=2, input_tokens=5, output_tokens=7)
    before = db.session_usage(session)
    schema = db._conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'usage'").fetchone()[0]
    assert 'delegation' not in schema and 'survived' not in schema
    _outcome(db, session, 1, 'coder', False, requests=9, input_tokens=900,
             output_tokens=90, cost_usd=1.0)
    assert db.session_usage(session) == before


def test_an_existing_database_gains_the_table_and_keeps_its_rows(tmp_path, workdir):
    home = tmp_path / 'home'
    old = Database.connect(home)
    session = old.create_session(workdir)
    old._conn.execute('DROP TABLE delegation_outcomes')
    old._conn.commit()
    old._conn.close()
    again = Database.connect(home)
    _outcome(again, session, 1, 'coder', True)
    assert len(again.delegation_outcomes()) == 1


# --- the cap ----------------------------------------------------------------


def _load(tmp_path, value: str):
    (tmp_path / 'config.toml').write_text(
        f'[delegation]\nmax_parallel = {value}\n', encoding='utf-8')
    return load_config(tmp_path).delegation.max_parallel


def test_max_parallel_defaults_to_two(tmp_path):
    assert DelegationConfig().max_parallel == 2
    assert load_config(tmp_path).delegation.max_parallel == 2


@pytest.mark.parametrize('value', ['1', '4'])
def test_max_parallel_accepts_one_to_four(tmp_path, value):
    assert _load(tmp_path, value) == int(value)


@pytest.mark.parametrize('value', ['0', '5', '2.5', 'true', '"2"'])
def test_max_parallel_refuses_anything_else(tmp_path, value):
    with pytest.raises(ValueError, match='max_parallel'):
        _load(tmp_path, value)


@pytest.mark.parametrize(('cap', 'waves'), [(1, 3), (2, 2), (4, 1)])
def test_the_quote_prices_the_cap(repo, cap, waves):
    plan = plan_partition('x', [f'src/{n}.py' for n in ('alpha', 'beta', 'gamma')],
                          workdir=repo, max_parallel=cap)
    payload = quote_payload(plan.quote)
    assert (payload['max_parallel'], payload['waves']) == (cap, waves)


@pytest.mark.parametrize('cap', [1, 2])
async def test_no_more_than_the_cap_run_at_once(repo, db, cap):
    fleet = _fleet(repo, db, max_parallel=cap)
    slow = f'\nRUN: {PY} -c "import time;time.sleep(1)"'
    await fleet.run(await fleet.plan('alpha', 'beta', 'gamma'),
                    [set_to(n, 2) + slow for n in ('alpha', 'beta', 'gamma')])
    running = peak = 0
    for e in fleet.events:
        running += (e['type'] == 'DELEGATION_STARTED') - (
            e['type'] == 'DELEGATION_COMPLETED')
        peak = max(peak, running)
    assert peak == cap
