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
"""R111 DE-5 (#482): the gated apply primitive.

The five proofs the ticket asks for: an applied delegation is recorded as the
author, a patch that does not apply is refused naming the hunk, a forbidden
path is refused and leaves a green tree, the apply Pattern Approval grants
nothing else, and all of it goes through one gate.
"""

import subprocess  # nosec B404 - test fixture spawns git only, argv list
import sys
from pathlib import Path

import pytest

from codingdude.apply import (
    DelegationLedger,
    apply_delegation,
    apply_patch_checked,
    detect_collision,
    diff_key,
    render_verdict,
    reverse_apply,
    touched_units,
)
from codingdude.delegation_result import patch_files

#: The project gate every fixture repo declares: green, and cheap.
GATE = f'{Path(sys.executable).as_posix()} -c "print(1)"'


def _git(workdir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607 - fixed argv, no shell
        ['git', *args], cwd=workdir, capture_output=True, text=True,
        check=True,
    ).stdout


def _commit(workdir: Path, message: str) -> None:
    _git(workdir, '-c', 'user.email=t@t', '-c', 'user.name=t', 'add', '-A')
    _git(workdir, '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit',
         '-qm', message)


def _repo(tmp_path: Path) -> Path:
    """A committed git repo with one module, so `git diff` is a real patch."""
    workdir = tmp_path / 'repo'
    (workdir / 'src').mkdir(parents=True)
    (workdir / 'src' / 'app.py').write_text(
        'def greet():\n'
        '    return "hi"\n'
        '\n'
        'def other():\n'
        '    return "other"\n',
        encoding='utf-8',
    )
    (workdir / '.codingdude.toml').write_text(
        f"[fleet]\ngate = '{GATE}'\n", encoding='utf-8')
    _git(workdir, 'init', '-q')
    _commit(workdir, 'init')
    return workdir


def _patch_for_edits(workdir: Path, edits: dict[str, str]) -> str:
    """The real patch a delegation would return, then restore the tree."""
    originals = {rel: (workdir / rel).read_bytes() for rel in edits}
    for rel, text in edits.items():
        (workdir / rel).write_text(text, encoding='utf-8')
    patch = _git(workdir, 'diff')
    for rel, data in originals.items():
        (workdir / rel).write_bytes(data)
    return patch


def _patch_for(workdir: Path, rel: str, new_text: str) -> str:
    return _patch_for_edits(workdir, {rel: new_text})


def _greet_patch(workdir: Path) -> str:
    return _patch_for(
        workdir, 'src/app.py',
        'def greet():\n    return "hello"\n\n'
        'def other():\n    return "other"\n',
    )


def _spy_gate(asked: list):
    """A gate that records being consulted; a refusal keeps `asked` empty."""
    async def gate(change, units, files, commands):  # pragma: no cover - must not run
        asked.append(change.delegation_id)

    return gate


# --- proof 1: it lands, exactly, and reverse-apply undoes it exactly --------


def test_apply_lands_the_patch_and_reverse_apply_restores_the_bytes(tmp_path):
    workdir = _repo(tmp_path)
    before = (workdir / 'src' / 'app.py').read_bytes()
    patch = _greet_patch(workdir)

    attempt = apply_patch_checked(workdir, patch)
    assert attempt.ok, attempt.detail
    assert attempt.files == ['src/app.py']
    assert b'hello' in (workdir / 'src' / 'app.py').read_bytes()

    undo = reverse_apply(workdir, patch)
    assert undo.ok, undo.detail
    assert (workdir / 'src' / 'app.py').read_bytes() == before


def test_an_accepted_verdict_records_the_delegation_as_the_author(tmp_path):
    workdir = _repo(tmp_path)
    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=_greet_patch(workdir),
                  files_in_scope=['src/app.py'])

    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1'))

    assert verdict.accepted and verdict.reason == 'applied'
    assert verdict.author == 'delegated:coder'
    assert verdict.files_touched == ['src/app.py']
    assert verdict.diff_key == diff_key(ledger.get('dlg-1').diff)
    assert 'src/app.py:greet' in verdict.units
    assert ledger.applied_units == {
        'src/app.py:greet': 'dlg-1',
    }
    text = render_verdict(verdict)
    assert 'status: accepted' in text and 'delegated:coder' in text


# --- proof 2: a patch that does not apply is refused naming the hunk --------


def test_a_patch_that_does_not_apply_is_refused_naming_the_hunk(tmp_path):
    workdir = _repo(tmp_path)
    patch = _greet_patch(workdir)
    # The main agent changed the same line meanwhile: the context is gone.
    (workdir / 'src' / 'app.py').write_text(
        'def greet():\n    return "already changed"\n', encoding='utf-8',
    )
    after_main = (workdir / 'src' / 'app.py').read_bytes()

    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=patch,
                  files_in_scope=['src/app.py'])
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1'))

    assert verdict.status == 'refused'
    assert verdict.reason == 'patch-does-not-apply'
    assert 'src/app.py' in verdict.detail and 'hunk at' in verdict.detail
    assert (workdir / 'src' / 'app.py').read_bytes() == after_main
    assert ledger.applied_units == {}          # nothing claimed


def test_a_patch_with_no_hunks_is_refused_with_the_reason(tmp_path):
    workdir = _repo(tmp_path)
    ledger = DelegationLedger()
    ledger.record('dlg-1', diff='--- a/src/app.py\n+++ b/src/app.py\n',
                  files_in_scope=['src/app.py'])
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1'))
    assert verdict.reason == 'patch-does-not-apply'
    assert 'no @@ hunks' in verdict.detail


def test_an_unknown_delegation_id_is_refused_rather_than_guessed(tmp_path):
    workdir = _repo(tmp_path)
    ledger = DelegationLedger()
    ledger.record('dlg-real', diff=_greet_patch(workdir),
                  files_in_scope=['src/app.py'])
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-typo'))
    assert verdict.status == 'refused'
    assert verdict.reason == 'mismatch-return-vs-diff'
    assert 'dlg-typo' in verdict.detail and 'dlg-real' in verdict.detail


# --- proof 3: a collision names both delegations, and merges nothing --------


def test_a_collision_names_both_delegations_and_changes_nothing(tmp_path):
    workdir = _repo(tmp_path)
    first = _greet_patch(workdir)
    second = _patch_for(
        workdir, 'src/app.py',
        'def greet():\n    return "hiya"\n\n'
        'def other():\n    return "other"\n',
    )
    ledger = DelegationLedger()
    ledger.record('dlg-a', function='coder', diff=first,
                  files_in_scope=['src/app.py'])
    ledger.record('dlg-b', function='coder', diff=second,
                  files_in_scope=['src/app.py'])

    applied = _run(apply_delegation(ledger, workdir, 'dlg-a'))
    assert applied.accepted
    landed = (workdir / 'src' / 'app.py').read_bytes()

    collided = _run(apply_delegation(ledger, workdir, 'dlg-b'))
    assert collided.status == 'refused'
    assert collided.reason == 'partition-collision'
    assert 'dlg-b' in collided.detail and 'dlg-a' in collided.detail
    assert 'src/app.py:greet' in collided.detail
    # Neither merged nor dropped silently: the tree still holds change one.
    assert (workdir / 'src' / 'app.py').read_bytes() == landed
    assert ledger.applied_units['src/app.py:greet'] == 'dlg-a'


def test_a_collision_in_a_unit_the_second_delegation_does_not_touch_is_none():
    applied = {'src/app.py:greet': 'dlg-a', 'src/app.py:other': 'dlg-a'}
    assert detect_collision('dlg-b', ['src/app.py:helper'], applied) is None
    report = detect_collision('dlg-b', ['src/app.py:other'], applied)
    assert report is not None and report.holders == ('dlg-a',)


def test_touched_units_resolve_the_enclosing_symbol_from_the_current_file(
        tmp_path):
    workdir = _repo(tmp_path)
    units = touched_units(_greet_patch(workdir), workdir)
    assert units == ['src/app.py:greet']


def test_a_non_code_file_degrades_to_the_whole_file_unit(tmp_path):
    workdir = _repo(tmp_path)
    (workdir / 'docs').mkdir()
    (workdir / 'docs' / 'note.md').write_text('one\n', encoding='utf-8')
    _commit(workdir, 'docs')
    patch = _patch_for(workdir, 'docs/note.md', 'two\n')
    assert touched_units(patch, workdir) == ['docs/note.md:*']


def test_a_multi_file_patch_claims_each_files_own_units_and_no_spurious_one(
        tmp_path):
    """The next file's `--- a/other.py` header is not a deletion of this file.

    Read as one, it lands a line number of the wrong file in the wrong
    section, which claims `file:*` and collides two unrelated delegations.
    """
    workdir = _repo(tmp_path)
    (workdir / 'src' / 'util.py').write_text(
        'def helper():\n    return 1\n', encoding='utf-8',
    )
    _commit(workdir, 'util')
    patch = _patch_for_edits(workdir, {
        'src/app.py': 'def greet():\n    return "hello"\n\n'
                      'def other():\n    return "other"\n',
        'src/util.py': 'def helper():\n    return 2\n',
    })

    assert patch_files(patch) == ['src/app.py', 'src/util.py']
    assert touched_units(patch, workdir) == [
        'src/app.py:greet', 'src/util.py:helper',
    ]


def test_a_deletion_only_patch_lands_and_names_the_file_it_removed(tmp_path):
    """`+++ /dev/null` names no file: the pre-image path is the file's name."""
    workdir = _repo(tmp_path)
    target = workdir / 'src' / 'app.py'
    original = target.read_bytes()
    target.unlink()
    patch = _git(workdir, 'diff')
    target.write_bytes(original)

    attempt = apply_patch_checked(workdir, patch)
    assert attempt.ok, attempt.detail
    assert attempt.files == ['src/app.py']
    assert not target.exists()

    undo = reverse_apply(workdir, patch)
    assert undo.ok, undo.detail
    assert target.read_bytes() == original


def test_a_forbidden_file_the_patch_deletes_mixed_with_an_edit_is_refused(
        tmp_path):
    """A deletion beside an allowed edit is checked against the brief too."""
    workdir = _repo(tmp_path)
    removed = workdir / 'src' / 'util.py'
    removed.write_text('def helper():\n    return 1\n', encoding='utf-8')
    _commit(workdir, 'util')
    original = removed.read_bytes()
    (workdir / 'src' / 'app.py').write_text(
        'def greet():\n    return "hello"\n\n'
        'def other():\n    return "other"\n', encoding='utf-8',
    )
    removed.unlink()
    patch = _git(workdir, 'diff')
    removed.write_bytes(original)
    _git(workdir, 'checkout', '--', 'src/app.py')
    asked: list = []

    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=patch,
                  files_in_scope=['src'], forbidden=['src/util.py'])
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1',
                                    before_apply=_spy_gate(asked)))

    assert verdict.status == 'refused'
    assert verdict.reason == 'forbidden-path'
    assert 'src/util.py' in verdict.detail
    assert asked == []
    assert removed.read_bytes() == original
    assert _git(workdir, 'status', '--porcelain') == ''


def test_a_rename_patch_names_both_paths_and_a_half_scoped_brief_refuses_it(
        tmp_path):
    """A rename touches two paths; a brief that scoped one did not allow both."""
    workdir = _repo(tmp_path)
    _git(workdir, 'mv', 'src/app.py', 'src/renamed.py')
    (workdir / 'src' / 'renamed.py').write_text(
        'def greet():\n    return "hello"\n\n'
        'def other():\n    return "other"\n', encoding='utf-8',
    )
    patch = _git(workdir, 'diff', '-M', 'HEAD')
    _git(workdir, 'reset', '-q', '--hard')

    assert patch_files(patch) == ['src/app.py', 'src/renamed.py']

    # The brief allows the path the file becomes, not the one it came from:
    # landing this rename would still change a path the brief excluded.
    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=patch,
                  files_in_scope=['src/renamed.py'], forbidden=['src/app.py'])
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1'))

    assert verdict.reason == 'forbidden-path'
    assert 'src/app.py' in verdict.detail
    assert _git(workdir, 'status', '--porcelain') == ''


# --- proof 4: a forbidden path is refused, and no tier can unlock it --------


def test_a_forbidden_path_is_refused_before_any_gate_and_leaves_a_green_tree(
        tmp_path):
    workdir = _repo(tmp_path)
    asked: list = []

    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=_greet_patch(workdir),
                  files_in_scope=['src/other.py'], forbidden=['src/app.py'])
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1',
                                    before_apply=_spy_gate(asked)))

    assert verdict.status == 'refused'
    assert verdict.reason == 'forbidden-path'
    assert 'src/app.py' in verdict.detail
    assert asked == []                     # the gate was never consulted
    assert _git(workdir, 'status', '--porcelain') == ''


def test_a_patch_outside_the_briefs_scope_is_refused_by_its_own_name(tmp_path):
    """R111 DE-9: a path the brief forbade and one it never named are different
    failures, and the closed refusal set keeps them apart."""
    workdir = _repo(tmp_path)
    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=_greet_patch(workdir),
                  files_in_scope=['src/elsewhere.py'])
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1'))
    assert verdict.reason == 'scope-violation'
    assert 'src/app.py' in verdict.detail
    assert _git(workdir, 'status', '--porcelain') == ''


def test_a_brief_with_no_boundary_at_all_is_refused_not_applied(tmp_path):
    workdir = _repo(tmp_path)
    ledger = DelegationLedger()
    ledger.record('dlg-1', diff=_greet_patch(workdir))  # files_in_scope=None
    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1'))
    assert verdict.reason == 'unscoped-brief'
    assert _git(workdir, 'status', '--porcelain') == ''


# --- proof 5: the apply pattern grants nothing else -------------------------


def test_the_apply_pattern_grants_no_shell_command_and_no_edit():
    from codingdude.approvals import (
        APPLY_PATTERN,
        APPROVED,
        ApprovalPolicy,
    )

    policy = ApprovalPolicy(patterns={APPLY_PATTERN})
    assert policy.decide_apply() == APPROVED
    # The same pattern is NOT a shell family: no command rides on it.
    for command in ('apply_delegation', 'git commit', 'git push --force',
                    'python -c "print(1)"', 'rm -rf /', 'uv run pytest -q'):
        assert policy.decide(command) != APPROVED, command


def test_the_apply_gate_follows_the_sessions_approval_mode():
    from codingdude.approvals import (
        APPLY_PATTERN,
        APPROVED,
        NEEDS_GATE,
        ApprovalPolicy,
    )

    # Gated on first use, unlocked by its own Pattern Approval afterwards.
    assert ApprovalPolicy().decide_apply() == NEEDS_GATE
    assert ApprovalPolicy(patterns={APPLY_PATTERN}).decide_apply() == APPROVED
    # An approved shell command does NOT unlock an apply.
    assert ApprovalPolicy(patterns={'git commit'}).decide_apply() == NEEDS_GATE
    # --yolo and unattended mode keep their full-off semantics.
    assert ApprovalPolicy(yolo=True).decide_apply() == APPROVED
    assert ApprovalPolicy(mode='unattended').decide_apply() == APPROVED
    assert ApprovalPolicy(mode='assisted').decide_apply() == APPROVED


# --- the tool: one gate, asked once, and it is the apply pattern ------------


def _capture_ledger(monkeypatch) -> dict:
    """Patch the ledger factory so the toolset's own ledger can be seeded.

    The toolset builds its ledger internally; a test that wants a *returned*
    delegation to apply has to record one on that same instance.
    """
    from codingdude import apply as apply_mod

    captured: dict = {}
    real_ledger = apply_mod.DelegationLedger

    def _spy(*args, **kwargs):
        ledger = real_ledger(*args, **kwargs)
        captured['ledger'] = ledger
        return ledger

    monkeypatch.setattr(apply_mod, 'DelegationLedger', _spy)
    return captured


def test_the_apply_tool_gates_on_its_own_pattern_and_renders_the_verdict(
        tmp_path, monkeypatch):
    from codingdude.approvals import APPLY_PATTERN, ApprovalPolicy
    from codingdude.tools import build_delegation_toolset

    workdir = _repo(tmp_path)
    patch = _greet_patch(workdir)
    captured = _capture_ledger(monkeypatch)

    answers = ['pattern']
    cards: list[str] = []

    async def ask(question: str) -> str:
        cards.append(question)
        return answers[0]

    policy = ApprovalPolicy(ask=ask)
    events: list[dict] = []
    toolset = build_delegation_toolset(
        workdir, subagent_model=None, approvals=policy, emitter=events.append,
    )
    tool = toolset.tools['apply_delegation']
    assert set(tool.function_schema.json_schema['properties']) == {
        'delegation_id', 'plan_id',
    }

    captured['ledger'].record('dlg-1', function='coder', diff=patch,
                              files_in_scope=['src/app.py'])
    result = _run(tool.function('dlg-1', 'plan-7'))

    assert 'status: accepted' in result
    assert 'author: delegated:coder' in result
    assert 'plan-7' in result
    # Two consents, because they are two things: landing another agent's change,
    # and running the project's gate over it.
    assert len(cards) == 2 and 'dlg-1' in cards[0]
    assert cards[1] == GATE
    assert APPLY_PATTERN in policy.patterns
    kinds = [e['type'] for e in events]
    assert kinds == ['APPLY_STARTED', 'APPLY_COMPLETED']
    assert events[-1]['verdict'] == 'accepted'
    assert events[-1]['author'] == 'delegated:coder'


def test_a_denied_apply_gate_changes_nothing(tmp_path, monkeypatch):
    from pydantic_ai.exceptions import ModelRetry

    from codingdude.approvals import ApprovalPolicy
    from codingdude.tools import build_delegation_toolset

    workdir = _repo(tmp_path)
    captured = _capture_ledger(monkeypatch)

    async def ask(question: str) -> str:
        return 'deny'

    toolset = build_delegation_toolset(
        workdir, subagent_model=None, approvals=ApprovalPolicy(ask=ask),
    )
    captured['ledger'].record('dlg-1', function='coder',
                              diff=_greet_patch(workdir),
                              files_in_scope=['src/app.py'])
    with pytest.raises(ModelRetry):
        _run(toolset.tools['apply_delegation'].function('dlg-1'))
    assert _git(workdir, 'status', '--porcelain') == ''


def test_a_gate_that_pushes_is_refused_before_anything_lands(
        tmp_path, monkeypatch):
    """`--yolo` approves every command; the push gate is not a command tier."""
    from pydantic_ai.exceptions import ModelRetry

    from codingdude.approvals import ApprovalPolicy
    from codingdude.tools import build_delegation_toolset

    workdir = _repo(tmp_path)
    (workdir / '.codingdude.toml').write_text(
        '[fleet]\ngate = "git push"\n', encoding='utf-8')
    _commit(workdir, 'gate')
    captured = _capture_ledger(monkeypatch)
    toolset = build_delegation_toolset(
        workdir, subagent_model=None, approvals=ApprovalPolicy(yolo=True))
    captured['ledger'].record('dlg-1', diff=_greet_patch(workdir),
                              files_in_scope=['src/app.py'])
    with pytest.raises(ModelRetry, match='push'):
        _run(toolset.tools['apply_delegation'].function('dlg-1'))
    assert _git(workdir, 'status', '--porcelain') == ''


def test_the_covering_check_after_an_apply_uses_the_runs_budget(
        tmp_path, monkeypatch):
    """#496 rule 1: the accepted-return trigger honours the setting too.

    Without it the applied-return path ran the covering tests against the
    module default while the engine used `[covering] budget_seconds`.
    """
    from codingdude import apply as apply_mod
    from codingdude.covering import CoverReport

    workdir = _repo(tmp_path)
    ledger = DelegationLedger()
    ledger.record('dlg-1', function='coder', diff=_greet_patch(workdir),
                  files_in_scope=['src/app.py'])
    seen: dict = {}

    async def spy(wd, files, budget_seconds):
        seen['budget'] = budget_seconds
        seen['files'] = list(files)
        return CoverReport(True, 'passed', tests=('tests/test_app.py',))

    monkeypatch.setattr(apply_mod, 'cover_files', spy)

    verdict = _run(apply_delegation(ledger, workdir, 'dlg-1',
                                    covering_budget=7))

    assert verdict.accepted and verdict.reason == 'applied'
    assert seen['budget'] == 7
    assert seen['files'] == ['src/app.py']
    assert 'covering tests: passed (1 files)' in render_verdict(verdict)


def _run(coro):
    """Drive one coroutine to completion (no pytest-asyncio marks needed)."""
    import asyncio

    return asyncio.run(coro)


@pytest.mark.parametrize(('landed', 'incoming', 'collides'), [
    ('a.py:*', 'a.py:greet', True),
    ('a.py:greet', 'a.py:*', True),
    ('a.py:Box', 'a.py:Box.open', True),
    ('a.py:Box.open', 'a.py:Box', True),
    ('a.py:Box.open', 'a.py:Box.shut', False),
    ('a.py:Box', 'a.py:Boxes', False),
    ('a.py:*', 'b.py:*', False),
])
def test_a_coarser_claim_collides_with_what_it_contains(landed, incoming, collides):
    """`file:*` is the claim of a change no definition encloses. Compared as a
    string it collided with nothing but itself, which is finer, not coarser."""
    report = detect_collision('dlg-b', [incoming], {landed: 'dlg-a'})
    assert (report is not None) is collides
