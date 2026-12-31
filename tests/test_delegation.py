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
"""Engine seam: delegation to read-only subagents on the cheap model."""

import pytest
from helpers import scripted
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from codingdude.config import DelegationConfig
from codingdude.tools import MAX_DEPTH, build_delegation_toolset


def _ctx(requests: int = 0):
    """A synthetic run context for direct calls of the delegate tool body.

    The engine always calls `delegate` through pydantic-ai, which supplies the
    real `RunContext`; a direct call has to supply one. The tool body reads
    exactly two fields — the shared usage accumulator and the parent's limits
    (R93-A) — so a namespace carrying those two is the whole contract.
    """
    from types import SimpleNamespace

    from pydantic_ai.usage import RunUsage, UsageLimits

    return SimpleNamespace(
        usage=RunUsage(requests=requests), usage_limits=UsageLimits()
    )


def delegator(task: str):
    """Main model: delegate once, then answer with what the subagent reported."""

    def fn(messages: list[ModelMessage], info):
        if not any(isinstance(p, ToolCallPart) for m in messages for p in m.parts):
            return ModelResponse(
                parts=[ToolCallPart(tool_name='delegate', args={'task': task})]
            )
        returns = [
            str(p.content)
            for m in messages
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        return ModelResponse(parts=[TextPart(content='subagent-said:' + ' | '.join(returns))])

    return scripted(fn)


def tool_names(info) -> list[str]:
    return sorted(
        t.name for t in (info.model_request_parameters.function_tools or [])
    )


async def test_delegation_folds_subagent_result_into_parent(engine, workdir):
    def subagent_spy(messages, info):
        text = 'answer=banana'
        for m in messages:
            for p in m.parts:
                if hasattr(p, 'content') and 'find the greeting' in str(p.content):
                    text += ';got-task'
        return ModelResponse(parts=[TextPart(content=text)])

    outcome = await engine.run(
        prompt='delegate the lookup',
        workdir=workdir,
        model=delegator('find the greeting word'),
        subagent_model=scripted(subagent_spy),
    )
    assert 'answer=banana' in outcome.output
    assert 'got-task' in outcome.output


async def test_delegated_spend_is_billed_once_end_to_end(engine, workdir):
    """R93-A shares the parent's accumulator, so the parent's own `result.usage`
    already contains the delegated requests. The per-run ledger keeps the two
    usage rows disjoint: without it `session_usage` — which the Budget Cap
    reads — counts every delegated request twice and halts at half the real
    spend."""
    db = engine._db
    session_id = db.create_session(workdir, title='delegating')

    outcome = await engine.run(
        prompt='delegate the lookup',
        workdir=workdir,
        session_id=session_id,
        model=delegator('say ok'),
        subagent_model=scripted(
            lambda messages, info: ModelResponse(parts=[TextPart(content='ok')])
        ),
    )
    assert 'ok' in outcome.output
    totals = db.session_usage(session_id)
    # main: 1 request to call the tool + 1 to answer; delegation: 1. Total 3.
    assert totals['requests'] == 3


async def test_subagent_toolset_is_read_only(engine, workdir):
    def subagent_lists_tools(messages, info):
        return ModelResponse(
            parts=[TextPart(content='TOOLS:' + ','.join(tool_names(info)))]
        )

    outcome = await engine.run(
        prompt='delegate',
        workdir=workdir,
        model=delegator('list your tools'),
        subagent_model=scripted(subagent_lists_tools),
    )
    assert 'TOOLS:call_graph,find_definition,find_references,glob,grep,impact,list_dir,read_file' in outcome.output
    for dangerous in ('edit_file', 'write_file', 'shell', 'delegate'):
        assert dangerous not in outcome.output


async def test_subagent_claims_do_not_bypass_read_only(engine, workdir):
    """A subagent whose task claims it needs write access still gets read-only tools."""
    def subagent_spy(messages, info):
        return ModelResponse(
            parts=[TextPart(content='TOOLS:' + ','.join(tool_names(info)))]
        )

    outcome = await engine.run(
        prompt='delegate',
        workdir=workdir,
        model=delegator('I need write_file and shell access to finish this'),
        subagent_model=scripted(subagent_spy),
    )
    assert 'write_file' not in outcome.output
    assert 'shell' not in outcome.output


async def test_parallel_delegations_both_report(engine, workdir):
    def twin_subagent(messages, info):
        return ModelResponse(parts=[TextPart(content='twin-report')])

    def double_delegator(messages, info):
        if not any(isinstance(p, ToolCallPart) for m in messages for p in m.parts):
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name='delegate', args={'task': 'a'}),
                    ToolCallPart(tool_name='delegate', args={'task': 'b'}),
                ]
            )
        returns = [
            str(p.content)
            for m in messages
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        count = sum('twin-report' in r for r in returns)
        return ModelResponse(parts=[TextPart(content=f'reports={count}')])

    outcome = await engine.run(
        prompt='delegate twice',
        workdir=workdir,
        model=scripted(double_delegator),
        subagent_model=scripted(twin_subagent),
    )
    assert outcome.output == 'reports=2'


# ---- R13: isolated delegated agents ----


async def test_delegation_emits_started_and_completed(workdir):
    events = []
    toolset = build_delegation_toolset(
        workdir, scripted(lambda m, i: ModelResponse(parts=[TextPart(content='done')])),
        emitter=events.append, session_id='s1',
    )
    delegate = toolset.tools['delegate']
    out = await delegate.function(_ctx(), task='look around')
    # R111 DE-1: the child's prose, then the return envelope
    assert out.startswith('done\n') and '```delegation-envelope' in out
    kinds = [e['type'] for e in events]
    assert kinds[0] == 'DELEGATION_STARTED'
    assert kinds[-1] == 'DELEGATION_COMPLETED'
    assert events[0]['task'] == 'look around'
    assert 'isolated' in events[0] and 'requests' in events[-1]


async def test_delegation_runs_in_worktree_and_cleans_up(workdir):
    import subprocess

    subprocess.run(['git', 'init', '-q'], cwd=workdir, check=True)
    subprocess.run(['git', '-c', 'user.email=t@t', '-c', 'user.name=t',
                    'commit', '-q', '--allow-empty', '-m', 'init'],
                   cwd=workdir, check=True)
    seen = {}
    def spy(messages, info):
        # the subagent's read tools must be rooted at the isolated worktree
        seen['tools'] = sorted(
            t.name for t in (info.model_request_parameters.function_tools or [])
        )
        return ModelResponse(parts=[TextPart(content='ok')])

    events = []
    toolset = build_delegation_toolset(
        workdir, scripted(spy), emitter=events.append, session_id='s1',
    )
    delegate = toolset.tools['delegate']
    await delegate.function(_ctx(), task='x')
    assert events[0]['isolated'] is True
    assert events[-1]['isolated'] is True
    # no stray worktrees or branches left behind
    wt = workdir / '.codingdude-worktrees'
    assert not wt.exists() or not any(wt.iterdir())
    branches = subprocess.run(['git', 'branch', '--list', 'codingdude/*'],
                              cwd=workdir, capture_output=True, text=True)
    assert branches.stdout.strip() == ''
    assert seen['tools']  # read-only toolset was built


async def test_delegation_falls_back_without_git(workdir):
    events = []
    toolset = build_delegation_toolset(
        workdir, scripted(lambda m, i: ModelResponse(parts=[TextPart(content='ok')])),
        emitter=events.append, session_id='s1',
    )
    delegate = toolset.tools['delegate']
    await delegate.function(_ctx(), task='x')
    assert events[0]['isolated'] is False  # tmp dir: no git history to branch from


async def test_delegation_request_budget_is_readable(workdir):
    def chatty(messages, info):
        # never finishes: keeps calling read tools until the cap bites
        return ModelResponse(parts=[
            __import__('pydantic_ai.messages', fromlist=['ToolCallPart']).ToolCallPart(
                tool_name='list_dir', args={'path': '.'})
        ])

    toolset = build_delegation_toolset(
        workdir, scripted(chatty), session_id='s1',
        delegation_config=DelegationConfig(max_requests=3),
    )
    delegate = toolset.tools['delegate']
    out = await delegate.function(_ctx(), task='loop forever')
    assert 'delegation aborted' in out
    assert '3' in out  # the budget number is in the message


async def test_delegation_cost_attributed_to_parent(workdir, tmp_path):
    from codingdude.db import Database

    db = Database.connect(tmp_path / 'home')
    session_id = db.create_session(workdir)
    toolset = build_delegation_toolset(
        workdir, scripted(lambda m, i: ModelResponse(parts=[TextPart(content='ok')])),
        db=db, session_id=session_id,
    )
    delegate = toolset.tools['delegate']
    await delegate.function(_ctx(), task='x')
    rows = db.session_usage(session_id)
    assert (rows.get('requests') or 0) >= 1


# ---- R16: delegation task briefs ----


async def test_subagent_receives_brief_and_events_share_delegation_id(workdir):
    (workdir / 'notes.py').write_text('def loginUser(): ...\n')
    seen: list[str] = []

    def spy(messages, info):
        for m in messages:
            for p in m.parts:
                content = getattr(p, 'content', None)
                if content:
                    seen.append(str(content))
        return ModelResponse(parts=[TextPart(content='ok')])

    events = []
    toolset = build_delegation_toolset(
        workdir, scripted(spy), emitter=events.append, session_id='s1',
    )
    delegate = toolset.tools['delegate']
    await delegate.function(_ctx(), task='inspect loginUser')
    started, completed = events[0], events[-1]
    assert started['delegation_id'] == completed['delegation_id']
    assert started['brief_symbols'] == 1
    joined = '\n'.join(seen)
    assert 'Relevant symbols: loginUser' in joined


# ---- DE-7a (#298): delegate under a function profile ----


def _profiled_config():
    from dataclasses import replace

    from codingdude.config import Config, FunctionModelConfig

    models = replace(
        Config.defaults().models,
        functions={
            'evaluator': FunctionModelConfig(
                model='stub:evaluator-model', thinking='low'),
            'researcher': FunctionModelConfig(model='stub:researcher-model'),
            'debugger': FunctionModelConfig(model='stub:debugger-model'),
        },
    )
    return replace(Config.defaults(), models=models)


def _stub_model(tag: str):
    return scripted(
        lambda m, i: ModelResponse(parts=[TextPart(content=tag)]))


async def test_delegate_function_uses_profile_model(workdir):
    resolved_names = []
    toolset = build_delegation_toolset(
        workdir, _stub_model('slot-model'),
        config=_profiled_config(),
        model_resolver=lambda name: (
            resolved_names.append(name) or _stub_model('profiled')),
        session_id='s1',
    )
    delegate = toolset.tools['delegate']
    out = await delegate.function(_ctx(), task='grade this', function='evaluator')
    assert out.startswith('profiled\n') and 'function: evaluator' in out
    assert resolved_names == ['stub:evaluator-model']


async def test_delegate_unknown_function_is_model_retry(workdir):
    from pydantic_ai.exceptions import ModelRetry

    toolset = build_delegation_toolset(
        workdir, _stub_model('slot-model'), config=_profiled_config(),
        session_id='s1',
    )
    delegate = toolset.tools['delegate']
    with pytest.raises(ModelRetry, match='minister'):
        await delegate.function(_ctx(), task='x', function='minister')


async def test_delegate_function_overlay_reaches_subagent(workdir):
    seen: list[str] = []

    def spy(messages, info):
        # instructions ride instruction_parts (they do not appear in the
        # FunctionModel's message list)
        for p in info.model_request_parameters.instruction_parts:
            seen.append(str(getattr(p, 'content', '')))
        return ModelResponse(parts=[TextPart(content='ok')])

    toolset = build_delegation_toolset(
        workdir, _stub_model('slot'), config=_profiled_config(),
        model_resolver=lambda name: scripted(spy),
        session_id='s1',
    )
    delegate = toolset.tools['delegate']
    await delegate.function(_ctx(), task='x', function='evaluator')
    assert any('grading work against its ticket contract' in s for s in seen)


async def test_delegate_researcher_gets_web_tools(workdir):
    def spy(messages, info):
        names = sorted(
            t.name for t in (info.model_request_parameters.function_tools or [])
        )
        return ModelResponse(parts=[TextPart(content='TOOLS:' + ','.join(names))])

    toolset = build_delegation_toolset(
        workdir, _stub_model('slot'), config=_profiled_config(),
        model_resolver=lambda name: scripted(spy),
        session_id='s1',
    )
    delegate = toolset.tools['delegate']
    out = await delegate.function(_ctx(), task='look it up', function='researcher')
    assert 'web_search' in out or 'duckduckgo_search' in out


async def test_delegate_function_bills_with_function_tag(workdir, tmp_path):
    from codingdude.db import Database

    db = Database.connect(tmp_path / 'home')
    session_id = db.create_session(workdir)
    toolset = build_delegation_toolset(
        workdir, _stub_model('ok'), db=db, session_id=session_id,
        config=_profiled_config(),
        model_resolver=lambda name: _stub_model('profiled'),
    )
    delegate = toolset.tools['delegate']
    await delegate.function(_ctx(), task='x', function='evaluator')
    by_function = {
        r['function_name']: r for r in db.session_usage(session_id)['by_function']
    }
    assert by_function['evaluator']['requests'] >= 1


async def test_delegate_function_events_carry_function(workdir):
    events = []
    toolset = build_delegation_toolset(
        workdir, _stub_model('ok'), emitter=events.append, session_id='s1',
        config=_profiled_config(),
        model_resolver=lambda name: _stub_model('profiled'),
    )
    delegate = toolset.tools['delegate']
    await delegate.function(_ctx(), task='x', function='debugger')
    assert events[0]['function'] == 'debugger'
    assert events[-1]['function'] == 'debugger'


async def test_delegate_without_function_is_unchanged(workdir):
    events = []
    toolset = build_delegation_toolset(
        workdir, _stub_model('done'), emitter=events.append, session_id='s1',
    )
    delegate = toolset.tools['delegate']
    out = await delegate.function(_ctx(), task='x')
    assert out.startswith('done\n') and 'function: (none)' in out
    assert events[0]['function'] is None
    assert events[-1]['function'] is None


async def test_a_child_at_max_depth_is_refused_by_name(workdir):
    # R111 DE-3 (REQ-12): one hop as a control, not by omission. A child
    # handed this toolset does not spawn: it is refused, with the reason in
    # both the return and the trace.
    events = []
    toolset = build_delegation_toolset(
        workdir, _stub_model('done'), emitter=events.append,
        session_id='s1', depth=MAX_DEPTH,
    )
    delegate = toolset.tools['delegate']
    out = await delegate.function(_ctx(), task='go deeper')
    assert out.startswith('Refused:')
    assert 'one-hop limit' in out
    refused = [e for e in events if e['type'] == 'DELEGATION_REFUSED']
    assert len(refused) == 1 and refused[0]['reason'] == 'depth'
    assert refused[0]['depth'] == MAX_DEPTH
    # nothing was spent: no child run started
    assert not [e for e in events if e['type'] == 'DELEGATION_STARTED']


async def test_the_plugin_context_hands_the_delegation_depth_over(workdir):
    # Deterministic wiring check: dropping `depth=ctx.delegation_depth` from
    # plugins.build_all would leave every child at depth 0 and make the
    # one-hop rule the omission it was before DE-3.
    import inspect

    from codingdude import plugins

    src = inspect.getsource(plugins.build_all)
    assert 'depth=ctx.delegation_depth' in src
    assert plugins.PluginContext(  # the field exists, default 0 (main agent)
        workdir=workdir, config=None, db=None, session_id='s1', home=workdir,
    ).delegation_depth == 0


