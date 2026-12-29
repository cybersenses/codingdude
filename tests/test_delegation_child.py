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
