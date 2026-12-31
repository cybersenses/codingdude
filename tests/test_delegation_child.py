"""What a writing subagent starts from, can edit, and is priced at (R111)."""
import re
from pathlib import Path

import pytest
from fleet import Fleet, git, make_repo, scripted, set_to
from pydantic_ai.messages import (
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from codingdude.db import Database
from codingdude.partition import plan_partition
from codingdude.worktrees import delegation_worktree


def editor(*calls):
    """A child that makes these tool calls in turn, then says what came back."""
    def fn(messages, info):
        back = [str(p.content) for m in messages for p in m.parts
                if isinstance(p, ToolReturnPart | RetryPromptPart)]
        if len(back) < len(calls):
            name, args = calls[len(back)]
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args)])
        return ModelResponse(parts=[TextPart(content='SAID ' + ' | '.join(back))])

    return scripted(fn)


async def delegate(fleet, scope=('src/alpha.py',)):
    text = await fleet.tools['delegate'].function(
        fleet.ctx, 'change alpha', write=True, files_in_scope=list(scope))
    return text, re.search(r'delegation_id: (\S+)', text)


async def test_a_child_edits_with_a_tool_and_keeps_the_line_endings(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'src/alpha.py').write_bytes(b'A = 1\r\nB = 2\r\n')
    git(repo, 'commit', '-qam', 'crlf')
    fleet = Fleet(repo, model=editor(
        ('edit_file', {'path': 'src/alpha.py', 'old_text': 'B = 2', 'new_text': 'B = 3'})))
    text, found = await delegate(fleet)
    assert '-B = 2' in text and '-A = 1' not in text
    assert (repo / 'src/alpha.py').read_bytes() == b'A = 1\r\nB = 2\r\n'
    await fleet.tools['apply_delegation'].function(found.group(1))
    assert (repo / 'src/alpha.py').read_bytes() == b'A = 1\r\nB = 3\r\n'


async def test_an_edit_outside_the_brief_is_refused_at_once(tmp_path):
    fleet = Fleet(make_repo(tmp_path), model=editor(
        ('write_file', {'path': 'src/new.py', 'content': 'x = 1\n'})))
    text, _ = await delegate(fleet)
    assert 'src/new.py' in text and 'outside the brief' in text
    assert '+x = 1' not in text


async def test_a_child_starts_from_the_work_that_is_not_committed(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'src/alpha.py').write_text('ALPHA = 5\n')
    (repo / 'notes.txt').write_text('new and untracked\n')
    (repo / 'src/gamma.py').unlink()
    before = git(repo, 'status', '--porcelain')
    fleet = Fleet(repo, model=editor(
        ('read_file', {'path': 'notes.txt'}),
        ('edit_file', {'path': 'src/alpha.py', 'old_text': '5', 'new_text': '6'})))
    text, found = await delegate(fleet)
    assert 'new and untracked' in text
    diff = text[text.index('diff --git'):]
    assert '-ALPHA = 5' in diff and 'notes.txt' not in diff and 'gamma' not in diff, (
        'only the child\'s own change comes back')
    assert git(repo, 'status', '--porcelain') == before, 'the main tree is not touched'
    await fleet.tools['apply_delegation'].function(found.group(1))
    assert (repo / 'src/alpha.py').read_text() == 'ALPHA = 6\n'


async def test_a_child_survives_the_tool_retries_the_main_agent_gets(tmp_path):
    """#502: a child ran with pydantic-ai's default of one retry, so the first
    deterministic edit failure ended it - the main agent gets 5."""
    fleet = Fleet(make_repo(tmp_path), model=editor(
        ('no_such_tool', {}), ('no_such_tool', {}), ('no_such_tool', {})))
    text, _ = await delegate(fleet)
    assert 'SAID' in text, 'the child must survive three retries, not stop at one'


async def test_a_second_fan_out_builds_on_the_first(tmp_path):
    fleet = Fleet(make_repo(tmp_path))
    await fleet.run(await fleet.plan('alpha', 'beta'), [set_to('alpha', 2), set_to('beta', 2)])
    with delegation_worktree(fleet.workdir, 'look') as (path, isolated):
        assert isolated
        assert (path / 'src/alpha.py').read_text().split()[-1] == '2'


def history(db, model='scripted', children=((40_000, 2_000, 60.0),) * 3):
    for i, (tokens_in, tokens_out, seconds) in enumerate(children):
        db.record_delegation_outcome(
            's', delegation_id=str(i), function=None, model=model, brief_kind='coding',
            status='returned', input_tokens=tokens_in, output_tokens=tokens_out,
            seconds=seconds)


@pytest.fixture
def db(tmp_path):
    return Database.connect(tmp_path / 'home')


async def test_the_quote_counts_what_children_really_cost(tmp_path, db):
    history(db, children=((10_000, 1_000, 30.0), (40_000, 2_000, 60.0), (90_000, 3_000, 500.0)))
    history(db, model='another', children=((1, 1, 1.0),))
    fleet = Fleet(make_repo(tmp_path), db=db, session='s', max_parallel=2)
    await fleet.plan('alpha', 'beta', 'gamma')
    quote = fleet.of('FANOUT_PLANNED')[0]['quote']
    assert quote['children_tokens'] == 3 * 42_000, 'the middle child, for each unit'
    assert quote['children_seconds'] == 2 * 60, 'three units, two at a time'
    assert '3 earlier subagents' in quote['children_basis']


def test_without_history_the_time_is_unknown_and_said_so(tmp_path):
    repo = make_repo(tmp_path)
    quote = plan_partition('x', ['src/alpha.py', 'src/beta.py'], workdir=Path(repo)).quote
    assert quote.children_seconds is None
    assert quote.children_tokens > quote.serial_tokens / 2
    assert 'no earlier subagent' in quote.children_basis


async def test_the_person_sees_the_price_before_approving(tmp_path, db):
    from codingdude.approvals import ApprovalPolicy

    history(db)
    asked = []

    async def ask(card):
        asked.append(card)
        return 'approve'

    fleet = Fleet(make_repo(tmp_path), db=db, session='s', policy=ApprovalPolicy(ask=ask))
    await fleet.run(await fleet.plan('alpha', 'beta'), [set_to('alpha', 2), set_to('beta', 2)])
    assert '84,000 tokens' in asked[0] and '1 minute' in asked[0]
    assert all(row['seconds'] > 0 for row in db.delegation_outcomes()[-2:]), (
        'and what these took is kept for the next quote')


# --- finding the way, and machine-checked code (R111) ----------------------

NAV = {'find_definition', 'find_references'}


def tool_names(seen):
    def fn(messages, info):
        seen.append({t.name for t in info.function_tools})
        return ModelResponse(parts=[TextPart(content='nothing to say')])

    return scripted(fn)


@pytest.mark.parametrize('write', [True, False])
async def test_every_subagent_can_look_up_definitions(tmp_path, write):
    seen: list[set] = []
    fleet = Fleet(make_repo(tmp_path), model=tool_names(seen))
    await fleet.tools['delegate'].function(
        fleet.ctx, 'x', write=write, files_in_scope=['src/alpha.py'] if write else None)
    assert NAV <= seen[0]


async def test_so_can_the_evaluator_and_the_reviewer(tmp_path, db):
    from codingdude.evaluator import WorkEvaluator
    from codingdude.planning import review_diff_findings

    seen: list[set] = []
    repo = make_repo(tmp_path)
    await WorkEvaluator(db, repo, tool_names(seen))._grading_session('evaluator', 'i', 'p')
    assert NAV <= seen[0]
    session = db.create_session(repo, title='t')
    (repo / 'src/alpha.py').write_text('ALPHA = 7\n')
    seen.clear()
    await review_diff_findings(db, session, tmp_path / 'home', tool_names(seen))
    assert NAV <= seen[0]


def linted_repo(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'ruff.toml').write_text('lint.select = ["F"]\n')
    (repo / 'src/alpha.py').write_text('import os\n\nALPHA = 1\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'one old finding')
    return repo


BREAK = ('edit_file', {'path': 'src/alpha.py', 'old_text': 'ALPHA = 1', 'new_text': 'ALPHA = missing'})


async def test_a_child_repairs_what_ruff_finds_in_its_own_change(tmp_path):
    prompts = []

    def fn(messages, info):
        text = str(messages[-1].parts[-1].content)
        prompts.append(text)
        if len(prompts) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=BREAK[0], args=BREAK[1])])
        if 'ruff' in text:
            return ModelResponse(parts=[ToolCallPart(tool_name='edit_file', args={
                'path': 'src/alpha.py', 'old_text': 'missing', 'new_text': '2'})])
        return ModelResponse(parts=[TextPart(content='done')])

    fleet = Fleet(linted_repo(tmp_path), model=scripted(fn))
    text, _ = await delegate(fleet)
    asked = next(p for p in prompts if 'ruff' in p)
    assert 'F821' in asked and 'src/alpha.py:3' in asked
    assert 'F401' not in asked, 'what was there before is not its problem'
    assert '+ALPHA = 2' in text and 'could_not_do: (none)' in text
    assert fleet.of('RUFF_CHECK')[-1]['findings'] == []


async def test_what_it_does_not_repair_is_reported(tmp_path):
    fleet = Fleet(linted_repo(tmp_path), model=editor(BREAK))
    text, _ = await delegate(fleet)
    line = next(ln for ln in text.splitlines() if ln.startswith('could_not_do'))
    assert 'F821' in line and 'ruff' in line


async def test_a_project_without_ruff_is_left_alone(tmp_path):
    fleet = Fleet(make_repo(tmp_path), model=editor(
        ('write_file', {'path': 'src/alpha2.py', 'content': 'x = missing\n'})))
    text, _ = await delegate(fleet, scope=('src/alpha2.py',))
    assert 'F821' not in text and not fleet.of('RUFF_CHECK')


async def test_running_out_during_the_repair_does_not_lose_the_work(tmp_path):
    def fn(messages, info):
        text = str(messages[-1].parts[-1].content)
        if 'ruff' in text:
            raise RuntimeError('the model endpoint went away')
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=BREAK[0], args=BREAK[1])])
        return ModelResponse(parts=[TextPart(content='done')])

    text, _ = await delegate(Fleet(linted_repo(tmp_path), model=scripted(fn)))
    assert '+ALPHA = missing' in text and 'ruff: src/alpha.py:3 F821' in text
