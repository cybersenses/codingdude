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
"""Consolidated fan-out: apply one, gate, apply the next (R111 DE-7, #484).

Everything here goes through the production tools (see `fleet.py`).
"""

import pytest
from fleet import GATE, PY, Fleet, child_model, git, make_repo, set_to
from helpers import scripted
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.usage import UsageLimits

from codingdude.approvals import ApprovalPolicy
from codingdude.tools import build_delegation_toolset


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path)


# --- the loop ---------------------------------------------------------------


async def test_two_disjoint_returns_land_in_order_each_behind_its_own_gate(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [set_to('alpha', 2), set_to('beta', 3)])
    assert (fleet.value('alpha'), fleet.value('beta')) == ('2', '3'), summary
    assert '2 of 2 changes landed' in summary
    assert (repo.parent / 'gate.log').read_text().count('run') == 2
    kinds = [e['type'] for e in fleet.events if e['type'].startswith('APPLY')]
    assert kinds == ['APPLY_STARTED', 'APPLY_COMPLETED'] * 2


async def test_the_return_that_turns_the_tree_red_is_named_and_only_it_goes(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(
        await fleet.plan('alpha', 'beta', 'gamma'),
        [set_to('alpha', 2), set_to('beta', 99), set_to('gamma', 4)])
    assert [fleet.value(n) for n in ('alpha', 'beta', 'gamma')] == ['2', '1', '4']
    assert '2 of 3 changes landed' in summary
    refused = summary.split('## Not landed')[1]
    assert 'set beta to 99' in refused and '3 failed: beta.py' in refused
    assert 'alpha' not in refused.split('##')[0]


async def test_a_collision_lands_neither_and_offers_a_new_partition(repo):
    """Beta's child strays into alpha's file. Which of the two is right is not
    a question a merge can answer."""
    fleet = Fleet(repo)
    stray = set_to('beta', 3) + f'\nRUN: {PY} edit.py src/alpha.py 7'
    summary = await fleet.run(await fleet.plan('alpha', 'beta', 'gamma'),
                              [set_to('alpha', 2), stray, set_to('gamma', 4)])
    assert [fleet.value(n) for n in ('alpha', 'beta', 'gamma')] == ['1', '1', '4']
    first, second = [e['delegation_id'] for e in fleet.of('DELEGATION_STARTED')][:2]
    refused = summary.split('## Not landed')[1]
    assert first in refused and second in refused
    assert 'partition-collision' in refused
    assert 'plan_fanout' in refused


async def test_a_child_that_dies_does_not_take_the_others_with_it(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              ['DO EXPLODE', set_to('beta', 3)])
    assert (fleet.value('alpha'), fleet.value('beta')) == ('1', '3')
    assert 'the model endpoint went away' in summary
    assert git(repo, 'worktree', 'list').count('\n') == 1


# --- one artifact -----------------------------------------------------------


@pytest.mark.parametrize('names', [('alpha', 'beta'), ('alpha', 'beta', 'gamma')])
async def test_the_human_gets_one_summary_whatever_n_is(repo, names):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan(*names),
                              [set_to(n, 2) for n in names])
    assert summary.count('# Consolidated change') == 1
    assert 'delegation-envelope' not in summary
    assert '```diff' not in summary, 'N diffs in one window is N reports'
    for section in ('## What changed', '## Evidence', '## Cost'):
        assert summary.count(section) == 1
    assert GATE in summary and '12 passed' in summary
    assert 'estimate' in summary


# --- isolation and spend ----------------------------------------------------


async def test_parallel_children_share_no_scratch(repo):
    """Both write `scratch.txt`, then read it: each finds only its own."""
    fleet = Fleet(repo, max_parallel=2)
    def task(name):
        # The wait overlaps the two children, so a shared file would show.
        return (f'DO scratch {name}\n'
                f'RUN: {PY} -c "import time;open(\'scratch.txt\',\'a\').write(\'{name} \');time.sleep(2)"\n'
                f'RUN: {PY} -c "print(open(\'scratch.txt\').read(),flush=True);import os;os.remove(\'scratch.txt\')"\n'
                f'RUN: {PY} edit.py src/{name}.py 2')

    returns = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [task('alpha'), task('beta')])
    assert '2 of 2' in returns
    assert not (repo / 'scratch.txt').exists()
    started = [e['type'] for e in fleet.events
               if e['type'] in ('DELEGATION_STARTED', 'DELEGATION_COMPLETED')]
    assert started[:2] == ['DELEGATION_STARTED'] * 2, 'the children never overlapped'


async def test_spend_is_charged_once_and_to_the_child_that_spent_it(repo, tmp_path):
    from codingdude.db import Database

    db = Database.connect(tmp_path / 'home')
    session = db.create_session(repo)
    fleet = Fleet(repo, db=db, session=session)
    extra = set_to('beta', 3) + f'\nRUN: {PY} -c "print(1)"'
    await fleet.run(await fleet.plan('alpha', 'beta'), [set_to('alpha', 2), extra])
    done = {e['delegation_id']: e['requests'] for e in fleet.of('DELEGATION_COMPLETED')}
    # The two children start concurrently (max_parallel 2), so the STARTED
    # order is a race: the charge is matched to the task that spent it.
    def charged_to(tag: str) -> list[int]:
        return [done[e['delegation_id']] for e in fleet.of('DELEGATION_STARTED')
                if tag in e['task']]

    assert charged_to('alpha to 2') == [2]
    assert charged_to('beta to 3') == [3]
    assert fleet.ctx.usage.requests == fleet.spend.requests == 5
    assert db.session_usage(session)['requests'] == 5
    assert fleet.spend.net(fleet.ctx.usage).requests == 0


async def test_the_children_together_stay_inside_the_sessions_ceiling(repo):
    """Each child sees its own accumulator, so each must be given a share."""
    fleet = Fleet(repo, limits=UsageLimits(request_limit=6))
    spin = 'DO spin\n' + '\n'.join([f'RUN: {PY} -c "print(1)"'] * 8)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'), [spin, spin])
    assert fleet.ctx.usage.requests <= 6
    assert '0 of 2' in summary


async def test_a_session_with_nothing_left_refuses_before_spending(repo):
    fleet = Fleet(repo, limits=UsageLimits(request_limit=5))
    fleet.ctx.usage.requests = 4
    with pytest.raises(ModelRetry, match='request_limit'):
        await fleet.run(await fleet.plan('alpha', 'beta'),
                        [set_to('alpha', 2), set_to('beta', 3)])
    assert not fleet.of('DELEGATION_STARTED')


# --- refusals ---------------------------------------------------------------


async def test_an_unknown_stale_or_miscounted_plan_is_refused_unspent(repo):
    fleet = Fleet(repo)
    old = await fleet.plan('alpha', 'beta')
    new = await fleet.plan('alpha', 'beta')
    tasks = [set_to('alpha', 2), set_to('beta', 3)]
    for plan_id, given, reason in [
        ('plan-9', tasks, 'unknown-plan'), ('', tasks, 'unknown-plan'),
        (old, tasks, 'stale-plan'), (new, tasks[:1], 'task-count-mismatch'),
    ]:
        with pytest.raises(ModelRetry, match=reason):
            await fleet.run(plan_id, given)
    assert not fleet.of('DELEGATION_STARTED')


async def test_a_plan_is_taken_once(repo):
    """Its units have landed: running it again pays for certain refusals."""
    fleet = Fleet(repo)
    plan = await fleet.plan('alpha', 'beta')
    tasks = [set_to('alpha', 2), set_to('beta', 3)]
    await fleet.run(plan, tasks)
    with pytest.raises(ModelRetry, match='stale-plan'):
        await fleet.run(plan, tasks)


async def test_a_child_cannot_fan_out(repo):
    events: list[dict] = []
    tools = build_delegation_toolset(
        repo, child_model(), approvals=ApprovalPolicy(yolo=True),
        emitter=events.append, depth=1).tools
    answer = await tools['delegate_many'].function(
        Fleet(repo).ctx, 'plan-1', ['a', 'b'])
    assert answer.startswith('Refused') and 'depth' in answer
    assert events[0]['type'] == 'DELEGATION_REFUSED'


async def test_consent_is_asked_once_and_before_anything_is_spent(repo):
    cards: list[str] = []

    async def deny(question):
        cards.append(question)
        return 'deny'

    fleet = Fleet(repo, policy=ApprovalPolicy(ask=deny))
    with pytest.raises(ModelRetry, match='DENIED'):
        await fleet.run(await fleet.plan('alpha', 'beta'),
                        [set_to('alpha', 2), set_to('beta', 3)])
    assert len(cards) == 1
    assert 'src/alpha.py' in cards[0] and 'src/beta.py' in cards[0]
    assert not fleet.of('DELEGATION_STARTED')


async def test_an_operator_halt_in_a_child_stops_the_run(repo):
    from codingdude.operator_files import OperatorHalt

    fleet = Fleet(repo)
    plan = await fleet.plan('alpha', 'beta')
    (repo / 'AGENT_STOP').write_text('stop')
    with pytest.raises(OperatorHalt):
        await fleet.run(plan, [set_to('alpha', 2), set_to('beta', 3)])
    assert fleet.value('alpha') == '1'
    assert git(repo, 'worktree', 'list').count('\n') == 1


async def test_a_plan_wide_acceptance_does_not_judge_one_unit(repo):
    """Seen in the #487 probe: `grep OLD_NAME a b c d` exits 1 exactly when the
    last unit is right, so the shared command took the correct change out. With a
    project gate, that gate alone judges each application."""
    fleet = Fleet(repo)
    whole_plan = 'git grep -q "= 1" -- src/alpha.py src/beta.py'
    await fleet.run(await fleet.plan('alpha', 'beta'),
                    [set_to('alpha', 2), set_to('beta', 3)], acceptance=whole_plan)
    assert (fleet.value('alpha'), fleet.value('beta')) == ('2', '3')


async def test_children_prove_their_work_with_the_projects_gate(repo):
    """Measured on ticket 374: the main agent handed every child the whole test
    suite. It never fitted the time one command gets, so three quarters of two
    runs went on suites that were cut off and started again."""
    prompts = []
    good = child_model().function

    def seen(messages, info):
        prompts.append(str(messages[0].parts[-1].content))
        return good(messages, info)

    fleet = Fleet(repo, model=scripted(seen))
    await fleet.run(await fleet.plan('alpha', 'beta'),
                    [set_to('alpha', 2), set_to('beta', 3)],
                    acceptance='uv run pytest -q')
    assert prompts and all(GATE in p for p in prompts)
    assert not any('uv run pytest -q' in p for p in prompts)


# --- graded by something that did not build it (R111 DE-8, #485) -------------


@pytest.fixture
def db(tmp_path):
    from codingdude.db import Database

    return Database.connect(tmp_path / 'home')


def _grader(db, workdir, answer, seen=None, session=''):
    """The production grader with a scripted model: `answer` is its verdict."""
    from codingdude.evaluator import WorkEvaluator

    def fn(messages, info):
        if seen is not None and 'prompt' not in seen:
            seen['prompt'] = '\n'.join(
                str(p.content) for p in messages[0].parts)
            seen['tools'] = sorted(
                t.name for t in info.model_request_parameters.function_tools)
        if answer is None or any(isinstance(p, ToolCallPart)
                                 for m in messages for p in m.parts):
            return ModelResponse(parts=[TextPart(content='done')])
        if isinstance(answer, Exception):
            raise answer
        return ModelResponse(parts=[ToolCallPart(
            tool_name='submit_verdict', args=answer)])

    return WorkEvaluator(db=db, workdir=workdir, model=scripted(fn),
                         db_session=session)


PASS = {'verdict': 'PASS', 'findings': [], 'summary': 'does what it says'}
LIES = {
    'verdict': 'NEEDS_WORK', 'summary': 'the diff is not what was claimed',
    'findings': [{'file': 'src/alpha.py', 'symbol': 'ALPHA', 'severity': 'high',
                  'note': 'claims 5, the diff sets 2'}],
}


async def test_a_green_gate_over_the_wrong_change_is_not_accepted(repo, db):
    seen: dict = {}
    fleet = Fleet(repo, grader=_grader(db, repo, LIES, seen))
    lie = set_to('alpha', 2).replace('set alpha to 2', 'set alpha to 5')
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [lie, set_to('beta', 3)])
    assert '12 passed' in summary, 'the gate was green'
    assert 'NOT ACCEPTED' in summary and 'grading-refused' in summary
    assert 'src/alpha.py' in summary and 'claims 5, the diff sets 2' in summary
    assert [e['verdict'] for e in fleet.of('CONSOLIDATION_GRADED')] == ['NEEDS_WORK']
    # What it was shown: the claims, the evidence and the assembled diff.
    assert 'set alpha to 5' in seen['prompt'] and '12 passed' in seen['prompt']
    assert '+ALPHA = 2' in seen['prompt'] and '+BETA = 3' in seen['prompt']


async def test_a_pass_accepts_and_the_verdict_chain_survives(repo, db):
    fleet = Fleet(repo, grader=_grader(db, repo, PASS))
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [set_to('alpha', 2), set_to('beta', 3)])
    assert 'NOT ACCEPTED' not in summary
    assert 'ACCEPTED' in summary and 'does what it says' in summary
    assert summary.count('- after dlg-') == 2


async def test_the_grader_is_read_only_and_sees_only_the_assembled_change(repo, db):
    (repo / 'edit.py').write_text('# my own unfinished work\n', encoding='utf-8')
    seen: dict = {}
    fleet = Fleet(repo, grader=_grader(db, repo, PASS, seen))
    beta = f'DO set beta to 3\nRUN: {PY} -c "p=\'src/beta.py\';s=open(p).read();open(p,\'w\',newline=\'\').write(s.replace(\'= 1\',\'= 3\'))"'
    await fleet.run(await fleet.plan('beta', 'gamma'),
                    [beta, beta.replace('beta', 'gamma')])
    assert seen['tools'] == [
        'call_graph', 'find_definition', 'find_references', 'glob', 'grep',
        'impact', 'list_dir', 'read_file', 'read_tool_result', 'submit_verdict']
    assert 'unfinished work' not in seen['prompt']


@pytest.mark.parametrize('answer', [None, RuntimeError('grader endpoint down')])
async def test_no_verdict_is_never_a_pass(repo, db, answer):
    fleet = Fleet(repo, grader=_grader(db, repo, answer))
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [set_to('alpha', 2), set_to('beta', 3)])
    assert 'NOT ACCEPTED' in summary
    assert fleet.value('alpha') == '2', 'the gated work is still there to grade'


async def test_a_pass_over_part_of_the_plan_does_not_read_as_done(repo, db):
    fleet = Fleet(repo, grader=_grader(db, repo, PASS))
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [set_to('alpha', 2), set_to('beta', 99)])
    assert 'ACCEPTED IN PART (1 of 2)' in summary


async def test_without_a_grader_the_summary_says_so(repo):
    fleet = Fleet(repo)
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [set_to('alpha', 2), set_to('beta', 3)])
    assert 'NOT ACCEPTED' in summary and 'not graded' in summary


async def test_nothing_landed_is_nothing_to_grade(repo, db):
    fleet = Fleet(repo, grader=_grader(db, repo, PASS))
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [set_to('alpha', 99), set_to('beta', 99)])
    assert 'NOT ACCEPTED' in summary
    assert not fleet.of('CONSOLIDATION_GRADED')


async def test_the_grade_is_recorded_on_the_attempt_but_never_counts_for_it(repo, db):
    """A consolidation PASS is not the ticket's PASS: it must neither unblock
    a release nor use up the attempt's three evaluator passes."""
    from codingdude.execution import EVALUATOR_CAP, ExecutionStore, build_execution_toolset

    db._conn.execute(
        'INSERT INTO tickets (workdir, title, body, status, created_at, updated_at)'
        " VALUES (?, 't', '', 'todo', 'x', 'x')", (str(repo),))
    ticket = db._conn.execute('SELECT max(id) FROM tickets').fetchone()[0]
    store = ExecutionStore(db, str(repo))
    passes: list[str] = []

    class TicketEvaluator:
        async def evaluate(self, ticket_id, attempt_id, trigger, step_index=None):
            passes.append(trigger)
            record = {'trigger': trigger, 'verdict': 'NEEDS_WORK',
                      'findings': [], 'summary': 'no'}
            store.record_evaluation(attempt_id, record)
            return record

    tools = build_execution_toolset(
        store, 's1', evaluator=TicketEvaluator()).tools
    await tools['claim_ticket'].function(ticket_id=ticket, plan_steps=['step'])
    attempt = store.resume_state(ticket)['id']

    for value in (2, 3, 4):
        grader = _grader(db, repo, PASS, session='s1')
        fleet = Fleet(repo, grader=grader)
        git(repo, 'checkout', '-q', '.')
        await fleet.run(await fleet.plan('alpha', 'beta'),
                        [set_to('alpha', value), set_to('beta', value)])
    assert [e['trigger'] for e in store.evaluations(attempt)] == ['consolidation'] * 3
    assert 'release blocked' in await tools['release_ticket'].function(status='done')
    assert EVALUATOR_CAP == 3
    assert 'NEEDS_WORK' in await tools['evaluate_work'].function(ticket)
    assert passes == ['release', 'manual']


def test_evaluate_keeps_its_ticket_contract():
    import inspect

    from codingdude.evaluator import WorkEvaluator

    assert list(inspect.signature(WorkEvaluator.evaluate).parameters) == [
        'self', 'ticket_id', 'attempt_id', 'trigger', 'step_index', 'copy']


# --- it still loads (R111) --------------------------------------------------


async def test_a_fan_out_that_breaks_a_file_nobody_was_given_is_not_accepted(repo):
    """Ticket 374: every unit did its own edit, and a fifth file stopped loading."""
    for name, text in {'pkg/__init__.py': '', 'pkg/user.py': 'from src.alpha import ALPHA\n',
                       'src/__init__.py': ''}.items():
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(text, encoding='utf-8', newline='\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'a user of alpha')

    class Approves:
        async def evaluate_consolidation(self, summary):
            from dataclasses import replace

            self.read = summary.render_markdown(graded=False)
            return replace(summary, grade={
                'verdict': 'PASS', 'summary': 'looks right', 'findings': []})

    grader = Approves()
    fleet = Fleet(repo, grader=grader)
    rename = f'DO rename\nRUN: {PY} -c "open(\'src/alpha.py\',\'w\').write(\'BETA = 2\')"'
    summary = await fleet.run(await fleet.plan('alpha', 'beta'),
                              [rename, set_to('beta', 2)])
    assert '2 of 2 changes landed' in summary
    broken = 'pkg/user.py: imports `ALPHA` from `src.alpha`'
    assert 'NOT ACCEPTED' in summary and broken in summary
    assert 'The grader said PASS: looks right' in summary
    assert broken in grader.read


# --- the assembled diff reaches the grader (R111 DE-8) ----------------------


def _make_summary(diff: str):
    from codingdude.acceptance import GateChoice
    from codingdude.apply import ApplyVerdict, diff_key
    from codingdude.consolidation import ConsolidationSummary, Return
    from codingdude.delegation_result import CommandEvidence, DelegationResult
    from codingdude.partition import FanoutQuote, PartitionPlan

    plan = PartitionPlan(
        plan_id='plan-1', basis='impact-derivation', units=(),
        quote=FanoutQuote(
            briefs_tokens=1, returns_tokens=1, reentry_tokens=1,
            collision_risk='none', serial_tokens=1, verdict='take',
            reason='disjoint and cheaper (estimate)',
            max_parallel=1, waves=1, children_tokens=1,
            children_seconds=None, children_basis='no earlier subagent',
        ),
    )
    gate = GateChoice('uv run pytest -q', 'default')
    result = DelegationResult(
        delegation_id='dlg-1', function=None, model='scripted',
        status='returned', claim='set alpha to 2', claim_source='block',
        diff=diff, files_touched=['src/alpha.py'], commands=[],
        tests=None, could_not_do=[], scope_violations=[], spend={},
    )
    return ConsolidationSummary(
        plan=plan, gate=gate,
        returns=(Return(task='set alpha to 2', result=result),),
        verdicts={'dlg-1': ApplyVerdict(
            delegation_id='dlg-1', status='accepted', reason='applied',
            detail='applied', diff_key=diff_key(diff),
            files_touched=['src/alpha.py'],
            gate=CommandEvidence('uv run pytest -q', 0, '12 passed'),
            claims=[], author='delegated:',
        )},
    )


async def test_the_assembled_diff_reaches_the_grader_within_the_cap(repo, db):
    from codingdude.evaluator import _DIFF_CAP

    seen: dict = {}
    grader = _grader(db, repo, PASS, seen)
    diff = ('diff --git a/src/alpha.py b/src/alpha.py\n'
            '@@ -1 +1 @@\n-ALPHA = 1\n+ALPHA = 2\n')
    summary = _make_summary(diff)
    result = await grader.evaluate_consolidation(summary)
    assert 'ALPHA = 2' in seen['prompt']
    assert result.grade['verdict'] == 'PASS'

    capped = diff + 'x' * (_DIFF_CAP + 500) + '\nTAIL_MARKER_UNIQUE_WORD'
    seen2: dict = {}
    grader2 = _grader(db, repo, PASS, seen2)
    await grader2.evaluate_consolidation(_make_summary(capped))
    assert 'cut at' in seen2['prompt']
    assert 'TAIL_MARKER_' not in seen2['prompt']


async def test_an_empty_assembled_diff_is_refused_unspent(repo, db):
    from helpers import scripted
    from pydantic_ai.messages import ModelResponse, TextPart

    from codingdude.evaluator import WorkEvaluator

    calls: list = []

    def fn(messages, info):
        calls.append(1)
        return ModelResponse(parts=[TextPart(content='done')])

    grader = WorkEvaluator(db=db, workdir=repo, model=scripted(fn))
    summary = _make_summary('')
    result = await grader.evaluate_consolidation(summary)
    assert result.grade['verdict'] == 'NO_VERDICT'
    assert 'not gradeable: no assembled diff' in result.grade['summary']
    assert result.grade['findings'] == []
    assert calls == []
