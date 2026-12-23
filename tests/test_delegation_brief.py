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
"""R16: delegation task briefs — verified symbols + contract excerpt."""

from codingdude.delegation import (
    DelegationBrief,
    brief_prompt,
    build_brief,
    candidate_symbols,
)


def _make_repo(tmp_path):
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'auth.py').write_text('def loginUser(): ...\n')
    (tmp_path / 'docs' / 'specs').mkdir(parents=True)
    (tmp_path / 'docs' / 'specs' / 'R1-auth.md').write_text(
        '# R1 auth\n\n## Contract\n- codingdude.auth.loginUser\n'
    )


def test_candidate_symbols_are_identifier_tokens():
    toks = candidate_symbols('check loginUser and _run_captured in tools.py')
    assert 'loginUser' in toks and '_run_captured' in toks
    assert len(toks) == len(set(toks))


def test_build_brief_verifies_symbols_against_workdir(tmp_path):
    _make_repo(tmp_path)
    brief = build_brief('inspect loginUser please', tmp_path, budget=40)
    assert brief.symbols == ['loginUser']  # 'inspect'/'please' don't exist
    assert brief.budget == 40


def test_build_brief_pulls_contract_mentioning_symbol(tmp_path):
    _make_repo(tmp_path)
    brief = build_brief('review loginUser', tmp_path, budget=40)
    assert brief.contract is not None
    assert 'loginUser' in brief.contract
    assert brief.contract_source == 'docs/specs/R1-auth.md'


def test_build_brief_no_contract_without_matching_symbol(tmp_path):
    _make_repo(tmp_path)
    brief = build_brief('unrelated work only', tmp_path, budget=40)
    assert brief.symbols == []
    assert brief.contract is None


def test_brief_prompt_bare_task_when_no_context():
    brief = DelegationBrief(task='do the thing', budget=40)
    assert brief_prompt(brief) == 'do the thing'


def test_brief_prompt_includes_symbols_and_contract():
    brief = DelegationBrief(
        task='review loginUser', budget=40, symbols=['loginUser'],
        contract='- codingdude.auth.loginUser',
        contract_source='docs/specs/R1-auth.md',
    )
    out = brief_prompt(brief)
    assert out.startswith('review loginUser')
    assert 'Relevant symbols: loginUser' in out
    assert 'docs/specs/R1-auth.md' in out
    assert 'codingdude.auth.loginUser' in out


# --- R111 DE-2 (#479): the coding brief ------------------------------------


def _coding_brief(**overrides):
    from codingdude.delegation import CodingBrief

    base = dict(
        task='add the sweep loop',
        files_in_scope=['src/codingdude/compactor.py'],
        acceptance='uv run pytest -q tests/test_compactor.py',
        partition='the background loop only; the store is DE-1s',
        forbidden=['src/codingdude/db.py'],
        evidence_required=['pytest summary line', 'the files touched'],
        budget=40,
        symbols=['MemoryCompactor'],
        contract='- MemoryCompactor sweeps newest first',
        contract_source='docs/specs/R111-fleet.md',
    )
    base.update(overrides)
    return CodingBrief(**base)


def test_coding_brief_prompt_renders_every_field():
    from codingdude.delegation import coding_brief_prompt

    out = coding_brief_prompt(_coding_brief())
    assert out.startswith('add the sweep loop')
    assert 'Files in scope (touch nothing outside these): ' \
        'src/codingdude/compactor.py' in out
    assert 'Partition: the background loop only' in out
    assert 'Acceptance (the command that proves it): ' \
        'uv run pytest -q tests/test_compactor.py' in out
    assert 'Forbidden: src/codingdude/db.py' in out
    assert 'Evidence required back: pytest summary line; ' \
        'the files touched' in out
    assert 'Request budget: 40' in out
    assert 'Relevant symbols: MemoryCompactor' in out
    assert 'docs/specs/R111-fleet.md' in out
    assert 'MemoryCompactor sweeps newest first' in out


def test_the_coding_brief_is_not_read_only_research():
    """REQ-1: a brief that says 'read-only research' is a defect here."""
    from codingdude.delegation import coding_brief_prompt
    from codingdude.prompts import load_prompt

    out = coding_brief_prompt(_coding_brief())
    assert 'read-only' not in out.lower()
    assert 'read-only' not in load_prompt('delegation-coding').lower()


#: The research prompt's bytes, pinned: DE-2 changes the *coding* path, so any
#: edit here has to be deliberate - update this digest on purpose.
RESEARCH_PROMPT_SHA256 = (
    '004e9d487ee23ee3ee327fd4965a8546b2149ce18473f09d3b29f42ca82f1187'
)


def test_the_research_prompt_is_byte_identical():
    """REQ-1 is scoped to coding delegations: the research path must not move."""
    import hashlib

    from codingdude.prompts import load_prompt

    text = load_prompt('delegation')
    # Digest the LOADED text, not the file on disk: the checkout's line endings
    # are the runner's business. CI checked the same prompt out CRLF
    # (`7bdb82d1...`) and failed a pin taken over raw file bytes; `read_text`
    # normalizes newlines, so this pin is the prompt, not the checkout.
    assert '\r' not in text
    assert hashlib.sha256(text.encode('utf-8')).hexdigest() == (
        RESEARCH_PROMPT_SHA256)
    assert text.splitlines()[0] == (
        'You are a CodingDude Subagent doing read-only research for the main '
        'agent.'
    )


def test_the_research_run_input_is_unchanged():
    """`brief_prompt` (research) keeps its exact old rendering."""
    from codingdude.delegation import DelegationBrief, brief_prompt

    assert brief_prompt(DelegationBrief(task='look around', budget=10)) == (
        'look around'
    )
    brief = DelegationBrief(task='t', budget=10, symbols=['loginUser'])
    assert brief_prompt(brief) == (
        't\n\nDelegation brief:\nRelevant symbols: loginUser'
    )


def test_a_scoped_coding_brief_needs_files_or_a_stated_partition():
    from codingdude.delegation import coding_brief_is_scoped

    assert coding_brief_is_scoped(['src/a.py'], '') is True
    assert coding_brief_is_scoped([], 'derived from the impact graph') is True
    assert coding_brief_is_scoped([], '   ') is False
    assert coding_brief_is_scoped([], '') is False
    assert coding_brief_is_scoped(None, '') is False


async def test_an_unscoped_write_delegation_is_refused_before_any_spend(
    engine, workdir,
):
    """REQ-1: no boundary, no delegation - and nothing is spent finding out."""
    from helpers import scripted
    from pydantic_ai.messages import (
        ModelMessage,
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
    )

    from codingdude.approvals import ApprovalPolicy

    state = {'called': False}

    def parent(messages: list[ModelMessage], info):
        if not state['called']:
            state['called'] = True
            return ModelResponse(parts=[ToolCallPart(
                tool_name='delegate', args={'task': 't', 'write': True})])
        returns = [
            str(p.content) for m in messages for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        return ModelResponse(parts=[TextPart(content=' | '.join(returns))])

    def child(messages: list[ModelMessage], info):
        raise AssertionError('the child must never run for a refused brief')

    outcome = await engine.run(
        prompt='delegate', workdir=workdir,
        model=scripted(parent), approvals=ApprovalPolicy(yolo=True),
        subagent_model=scripted(child),
    )
    assert 'unscoped-brief' in outcome.output


def test_the_coding_prompt_is_a_real_instruction_file():
    from codingdude.prompts import load_prompt

    text = load_prompt('delegation-coding')
    assert 'git worktree' in text
    assert 'acceptance' in text.lower()


def test_the_delegate_description_names_the_coding_arguments(tmp_path):
    """Five new model-visible arguments are useless undocumented (#479)."""
    from codingdude.tools import build_delegation_toolset

    toolset = build_delegation_toolset(tmp_path, subagent_model=None)
    tool = toolset.tools['delegate']
    description = tool.description or ''
    assert 'files_in_scope' in description
    assert 'acceptance' in description
    schema = tool.function_schema.json_schema
    assert {'files_in_scope', 'acceptance', 'partition', 'forbidden',
            'evidence_required'} <= set(schema['properties'])


async def test_a_coding_delegation_gets_the_coding_brief_and_instructions(
    engine, workdir,
):
    """The child must not be told 'read-only research' while holding a shell."""
    from helpers import scripted
    from pydantic_ai.messages import (
        ModelMessage,
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
    )

    from codingdude.approvals import ApprovalPolicy

    seen: list[str] = []

    def child(messages: list[ModelMessage], info):
        seen.extend(
            str(getattr(p, 'content', '')) for m in messages for p in m.parts
        )
        return ModelResponse(parts=[TextPart(content='done')])

    state = {'called': False}

    def parent(messages: list[ModelMessage], info):
        if not state['called']:
            state['called'] = True
            return ModelResponse(parts=[ToolCallPart(
                tool_name='delegate',
                args={'task': 'add the sweep loop', 'write': True,
                      'files_in_scope': ['src/a.py'],
                      'acceptance': 'uv run pytest -q tests/test_a.py',
                      'partition': 'the loop only'},
            )])
        returns = [
            str(p.content) for m in messages for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        return ModelResponse(parts=[TextPart(content=' | '.join(returns))])

    await engine.run(
        prompt='delegate', workdir=workdir, model=scripted(parent),
        approvals=ApprovalPolicy(yolo=True), subagent_model=scripted(child),
    )
    joined = '\n'.join(seen)
    assert 'Coding brief:' in joined
    assert 'Files in scope (touch nothing outside these): src/a.py' in joined
    assert 'Acceptance (the command that proves it): uv run pytest' in joined
    assert 'Partition: the loop only' in joined
    assert 'read-only research' not in joined
