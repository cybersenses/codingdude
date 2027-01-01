"""Delegation in an existing branch or worktree: kept, not torn down."""
import re

import pytest
from fleet import Fleet, git, make_repo, scripted
from pydantic_ai.messages import ModelResponse, TextPart


def simple(messages, info):
    return ModelResponse(parts=[TextPart(content='SAID ok')])


@pytest.fixture
def repo(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, 'branch', 'feature')
    return repo


def make_fleet(repo):
    return Fleet(repo, model=scripted(simple))


async def delegate(fleet, **kw):
    return await fleet.tools['delegate'].function(fleet.ctx, 'look around', **kw)


async def test_unknown_branch_is_refused_with_no_spend(repo):
    fleet = make_fleet(repo)
    text = await delegate(fleet, branch='no-such-branch')
    assert 'no-such-branch' in text
    assert 'refused' in text.lower()
    assert fleet.spend.requests == 0


async def test_unknown_worktree_is_refused_with_no_spend(repo):
    fleet = make_fleet(repo)
    text = await delegate(fleet, worktree='no-such-worktree')
    assert 'no-such-worktree' in text
    assert 'refused' in text.lower()
    assert fleet.spend.requests == 0


async def test_branch_worktree_is_kept_and_named(repo):
    fleet = make_fleet(repo)
    text = await delegate(fleet, branch='feature')
    assert re.search(r'tree: branch feature at', text)
    assert (repo / '.codingdude-worktrees' / 'feature').exists()
    assert 'feature' in git(repo, 'branch', '--list')


async def test_fresh_worktree_is_named_and_torn_down(repo):
    fleet = make_fleet(repo)
    text = await delegate(fleet)
    assert re.search(r'tree: worktree ', text)
    wt = repo / '.codingdude-worktrees'
    assert not wt.exists() or not any(wt.iterdir())


async def test_aborted_delegation_leaves_no_worktree(repo):
    def explode(messages, info):
        raise RuntimeError('the model endpoint went away')

    fleet = Fleet(repo, model=scripted(explode))
    with pytest.raises(RuntimeError):
        await delegate(fleet)
    listing = git(repo, 'worktree', 'list')
    assert 'delegation-' not in listing
    wt = repo / '.codingdude-worktrees'
    assert not wt.exists() or not any(wt.iterdir())


async def test_write_delegation_into_session_worktree_is_refused(repo):
    fleet = make_fleet(repo)
    text = await delegate(fleet, write=True, worktree=str(repo),
                         files_in_scope=['src/alpha.py'])
    assert 'refused' in text.lower()
    assert 'own' in text.lower()
    assert str(repo) in text
    assert fleet.spend.requests == 0


async def test_write_delegation_on_current_branch_is_refused(repo):
    fleet = make_fleet(repo)
    branch = git(repo, 'rev-parse', '--abbrev-ref', 'HEAD').strip()
    text = await delegate(fleet, write=True, branch=branch,
                         files_in_scope=['src/alpha.py'])
    assert 'refused' in text.lower()
    assert 'own' in text.lower()
    assert fleet.spend.requests == 0


async def test_read_only_delegation_in_session_worktree_is_not_refused(repo):
    fleet = make_fleet(repo)
    text = await delegate(fleet, worktree=str(repo))
    assert 'refused' not in text.lower()
    assert 'own' not in text.lower()
