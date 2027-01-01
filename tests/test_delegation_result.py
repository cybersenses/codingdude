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
"""R111 DE-1 (#478): the delegation return envelope."""

import json
from pathlib import Path

import pytest
from helpers import scripted
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from codingdude.approvals import ApprovalPolicy
from codingdude.delegation_result import (
    ENVELOPE_LANG,
    DelegationResult,
    assemble_result,
    parse_result_block,
    patch_files,
    render_envelope,
    result_block_instruction,
    scope_violations,
)

POLICY = ApprovalPolicy(yolo=True)
DIFF = (
    'diff --git a/probe.txt b/probe.txt\n'
    'index 0000000..e69de29\n'
    '--- a/probe.txt\n'
    '+++ b/probe.txt\n'
    '@@ -0,0 +1 @@\n'
    '+hi\n'
)


def _result(**overrides):
    base = dict(
        delegation_id='dlg-1',
        function='coder',
        model='deepseek-flash',
        status='returned',
        claim='tests pass',
        claim_source='block',
        diff='',
        files_touched=[],
        commands=[],
        tests=None,
        could_not_do=[],
        scope_violations=[],
        spend={'requests': 2, 'input_tokens': 10, 'output_tokens': 5,
               'cost_usd': 0.01},
    )
    base.update(overrides)
    return DelegationResult(**base)


def _block(payload) -> str:
    return 'prose\n```delegation-result\n' + json.dumps(payload) + '\n```\n'


def test_a_child_that_ignores_the_block_still_yields_an_envelope():
    """§3.3: the envelope can never be missing - the gap is visible, not silent."""
    result = assemble_result(
        delegation_id='dlg-1', function=None, model='m',
        child_output='I looked around and found nothing.\nMore prose.',
    )
    assert result.claim_source == 'prose'
    assert result.claim == 'I looked around and found nothing.'
    assert result.defects == ['no delegation-result block in the return']
    assert result.status == 'returned'


def test_an_empty_child_output_still_satisfies_the_claim_invariant():
    result = assemble_result(
        delegation_id='dlg-1', function=None, model='m', child_output='   ',
    )
    assert result.claim == '(no claim returned)'


def test_a_malformed_block_is_recorded_not_raised():
    payload, defect = parse_result_block(
        'x\n```delegation-result\n{not json\n```\n'
    )
    assert payload is None
    assert 'not valid JSON' in defect


def test_a_block_that_is_not_an_object_is_recorded_not_raised():
    payload, defect = parse_result_block('```delegation-result\n[1, 2]\n```')
    assert payload is None
    assert 'JSON object' in defect


def test_the_last_block_wins():
    text = _block({'claim': 'first'}) + _block({'claim': 'second'})
    payload, defect = parse_result_block(text)
    assert payload is not None and payload['claim'] == 'second'
    assert defect == ''


def test_block_fields_reach_the_result():
    result = assemble_result(
        delegation_id='dlg-1', function='coder', model='m',
        child_output=_block({
            'claim': 'did the thing',
            'commands': [{'command': 'pytest -q', 'exit_code': 0,
                          'key_output_line': '12 passed'}],
            'files_touched': ['src/a.py'],
            'could_not_do': ['the docs'],
        }),
        spend={'requests': 1, 'input_tokens': 2, 'output_tokens': 3,
               'cost_usd': 0.0},
    )
    assert result.claim_source == 'block'
    assert result.claim == 'did the thing'
    assert result.commands[0].command == 'pytest -q'
    assert result.commands[0].exit_code == 0
    assert result.files_touched == ['src/a.py']
    assert result.could_not_do == ['the docs']
    assert result.defects == []


def test_wrong_types_are_dropped_and_named():
    """A bad row costs the row, not the run - and the defect is visible."""
    result = assemble_result(
        delegation_id='dlg-1', function=None, model='m',
        child_output=_block({
            'claim': 'c',
            'commands': [
                {'command': 'pytest -q', 'exit_code': 'zero'},
                {'command': 'git status', 'exit_code': 0},
            ],
            'files_touched': 'src/a.py',
            'could_not_do': [1, 'real'],
        }),
    )
    assert [c.command for c in result.commands] == ['git status']
    assert result.files_touched == []
    assert result.could_not_do == ['real']
    joined = '; '.join(result.defects)
    assert 'commands[0]' in joined
    assert 'files_touched' in joined
    assert 'could_not_do[0]' in joined


def test_unknown_keys_are_ignored():
    payload, defect = parse_result_block(_block({'claim': 'c', 'nonsense': 1}))
    assert payload is not None and 'nonsense' not in payload
    assert defect == ''


def test_scope_violations_name_both_kinds_of_escape():
    violations = scope_violations(
        ['src/a.py', 'src/b.py', 'CHANGELOG.md', 'src/a.pyc'],
        files_in_scope=['src/a.py', 'src/a.pyc'],
        forbidden=['CHANGELOG.md'],
    )
    assert violations == [
        'src/b.py (outside files_in_scope)',
        'CHANGELOG.md (forbidden)',
    ]


def test_files_touched_comes_from_the_patch_when_the_child_reported_none():
    result = assemble_result(
        delegation_id='dlg-1', function=None, model='m',
        child_output=_block({'claim': 'c'}), diff=DIFF,
    )
    assert result.files_touched == ['probe.txt']
    assert patch_files(DIFF) == ['probe.txt']


def test_the_returned_invariants_are_enforced():
    with pytest.raises(ValueError, match='needs a claim'):
        _result(claim='  ')
    with pytest.raises(ValueError, match='needs a reason'):
        _result(status='aborted', reason=None)


def test_render_keeps_the_diff_byte_exact_in_its_own_fence():
    rendered = render_envelope(_result(diff=DIFF, files_touched=['probe.txt']))
    assert f'```{ENVELOPE_LANG}\n' in rendered
    assert '```diff\n' + DIFF + '\n```' in rendered
    assert rendered.count('```diff') == 1


def test_a_malformed_block_is_unparsed_and_a_missing_one_is_not():
    """Two different failures (design #8 §6): ignored vs answered badly."""
    malformed = assemble_result(
        delegation_id='dlg-1', function=None, model='m',
        child_output='prose\n```delegation-result\n{oops\n```\n',
    )
    assert malformed.unparsed is True
    assert malformed.claim_source == 'prose'
    missing = assemble_result(
        delegation_id='dlg-1', function=None, model='m', child_output='prose',
    )
    assert missing.unparsed is False
    assert missing.claim_source == 'prose'
    good = assemble_result(
        delegation_id='dlg-1', function=None, model='m',
        child_output=_block({'claim': 'c'}),
    )
    assert good.unparsed is False and good.claim_source == 'block'


def test_render_states_the_unparsed_flag():
    rendered = render_envelope(assemble_result(
        delegation_id='dlg-1', function=None, model='m',
        child_output='```delegation-result\n{oops\n```',
    ))
    assert 'unparsed: true' in rendered
    assert 'unparsed: false' not in rendered


def test_render_shows_the_defect_when_the_child_wrote_no_block():
    rendered = render_envelope(assemble_result(
        delegation_id='dlg-1', function=None, model='m', child_output='prose',
    ))
    assert 'claim_source: prose' in rendered
    assert 'envelope_defects: no delegation-result block' in rendered


def test_the_instruction_names_the_block_the_parser_reads():
    assert '```delegation-result' in result_block_instruction()


def _git(workdir: Path, *args: str) -> str:
    import shutil
    import subprocess  # nosec B404 - test fixture spawns git only, argv list

    git = shutil.which('git') or 'git'
    result = subprocess.run(
        [git, *args], cwd=workdir, capture_output=True, text=True,
    )  # nosec B603 - test fixture, fixed argv list, no shell
    return result.stdout.strip()


def _init_repo(workdir: Path) -> None:
    _git(workdir, 'init', '-q')
    _git(workdir, '-c', 'user.email=t@t', '-c', 'user.name=t',
         'commit', '-q', '--allow-empty', '-m', 'init')


def delegator(call_args):
    state = {'called': False}

    def fn(messages: list[ModelMessage], info):
        if not state['called']:
            state['called'] = True
            return ModelResponse(parts=[
                ToolCallPart(tool_name='delegate', args=call_args)])
        returns = [
            str(p.content) for m in messages for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        return ModelResponse(
            parts=[TextPart(content='parent:' + ' | '.join(returns))])

    return scripted(fn)


def child_text(text):
    def fn(messages: list[ModelMessage], info):
        return ModelResponse(parts=[TextPart(content=text)])

    return scripted(fn)


async def test_a_delegation_return_carries_the_envelope(engine, workdir):
    _init_repo(workdir)
    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 't'}),
        subagent_model=child_text(_block({
            'claim': 'found the flag',
            'commands': [{'command': 'git log', 'exit_code': 0,
                          'key_output_line': 'abc123 init'}],
            'files_touched': [],
            'could_not_do': [],
        })),
    )
    out = outcome.output
    assert '```delegation-envelope' in out
    assert 'claim_source: block' in out
    assert 'claim: found the flag' in out
    assert 'status: returned' in out
    assert 'git log -> exit 0 (abc123 init)' in out
    assert 'delegation_id: dlg-' in out


async def test_a_prose_only_return_is_marked_prose(engine, workdir):
    _init_repo(workdir)
    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 't'}),
        subagent_model=child_text('No block here, just an answer.'),
    )
    assert 'claim_source: prose' in outcome.output
    assert 'claim: No block here, just an answer.' in outcome.output


async def test_the_sandbox_diff_lands_in_the_envelope(engine, workdir):
    _init_repo(workdir)

    def writing_child(messages: list[ModelMessage], info):
        if not any(isinstance(p, ToolReturnPart)
                   for m in messages for p in m.parts):
            return ModelResponse(parts=[
                ToolCallPart(tool_name='exec_in_sandbox',
                             args={'command': 'echo hi > probe.txt'})])
        return ModelResponse(parts=[TextPart(content=_block({
            'claim': 'wrote probe.txt', 'commands': [],
            'files_touched': ['probe.txt'], 'could_not_do': [],
        }))])

    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=delegator({'task': 'try a change', 'write': True,
                            'files_in_scope': ['probe.txt']}),
        approvals=POLICY,
        subagent_model=scripted(writing_child),
    )
    out = outcome.output
    assert 'Sandbox diff' in out
    assert '```diff' in out and 'probe.txt' in out
    assert 'files_touched: probe.txt' in out


def test_an_assembled_result_carrying_a_tree_renders_the_tree_line():
    result = assemble_result(
        delegation_id='dlg-1', function=None, model='m',
        child_output=_block({'claim': 'c'}),
        tree='worktree .codingdude-worktrees/delegation-1a2b3c4d',
    )
    rendered = render_envelope(result)
    assert 'tree: worktree .codingdude-worktrees/delegation-1a2b3c4d' in rendered


def test_a_result_with_no_tree_renders_no_tree_line():
    result = _result(tree='')
    rendered = render_envelope(result)
    assert 'tree:' not in rendered
