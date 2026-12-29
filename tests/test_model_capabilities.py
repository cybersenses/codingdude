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
"""The model's own platform decides: context, output cap, thinking modes.

Measured before this change, on the operator's machine: `off` never reached the
local gemma, which thinks unless told not to; its 262,144-token window was cut
to 128,000 by a DeepSeek fallback whose real window is 1,048,576; and a model
set on a role was never asked anything.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import FunctionModel

from codingdude import context
from codingdude.capabilities import (
    ThinkingSupport,
    supports_thinking,
    thinking_setting,
    thinking_support_for,
    will_think,
)
from codingdude.config import (
    FunctionModelConfig,
    ModelLineup,
    ProviderDef,
    load_config,
)
from codingdude.context import (
    ContextManager,
    completion_limit_for,
    model_limit_for,
    prime_context_lengths,
)
from codingdude.engine import Engine, _model_from_name
from codingdude.run_pipeline import (
    BoundMaxTokens,
    context_manager_for,
    operator_model_name,
    prefill_timeout,
)

MAGNITUDE = 'http://127.0.0.1:10100/inference/v1'
#: `/models` entries as the two platforms return them (magnitude read live;
#: DeepSeek from its API reference).
GEMMA_ENTRY = {
    'id': 'hf:unsloth/gemma-x', 'context_length': 262_144,
    'supported_parameters': ['max_tokens', 'tools', 'reasoning_effort'],
    'reasoning': {'supported_efforts': ['none', 'high'],
                  'default_effort': 'high', 'default_enabled': True,
                  'mandatory': False},
    'top_provider': {'context_length': 262_144, 'max_completion_tokens': 32_768},
}
DEEPSEEK_ENTRY = {
    'id': 'deepseek-flash', 'context_window': 1_048_576,
    'max_output_tokens': 393_216,
    'effort': {'supported_levels': ['low', 'high', 'max'],
               'default_level': 'high'},
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ('DEEPSEEK_API_KEY', 'ZAI_API_KEY', 'MAGNITUDE_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    context.reset_probe_cache()
    yield
    context.reset_probe_cache()


def _lineup(**overrides) -> ModelLineup:
    return ModelLineup(**{
        'main': 'magnitude:hf:unsloth/gemma-x',
        'subagent': 'magnitude:hf:unsloth/gemma-x',
        'fallback': 'deepseek:deepseek-flash', **overrides,
    })


PROVIDERS = {
    'magnitude': ProviderDef(base_url=MAGNITUDE),
    'deepseek': ProviderDef(api_key='stored-key'),
}


def _platforms(calls: list | None = None, *extra: dict):
    def send(url, headers, body):
        if calls is not None:
            calls.append((url, headers))
        entries = (
            [GEMMA_ENTRY, *extra] if url.startswith(MAGNITUDE)
            else [{'id': 'deepseek-other', 'context_window': 1}, DEEPSEEK_ENTRY]
        )
        return 200, json.dumps({'data': entries})
    return send


# --- reading it -------------------------------------------------------------


def test_local_and_cloud_platforms_are_both_read_once_each():
    calls: list = []
    measured = prime_context_lengths(
        _lineup(), PROVIDERS, transport=_platforms(calls))
    assert measured == {
        'magnitude:hf:unsloth/gemma-x': 262_144,
        'deepseek:deepseek-flash': 1_048_576,
    }
    assert sorted(url for url, _ in calls) == [
        MAGNITUDE + '/models', 'https://api.deepseek.com/v1/models']
    assert completion_limit_for('deepseek-flash') == 393_216
    assert thinking_support_for('deepseek-flash') == ThinkingSupport(
        supported=True, efforts=frozenset({'low', 'high', 'max'}),
        by_default=True)


def test_role_models_and_a_model_picked_for_one_run_are_read_too():
    lineup = _lineup(functions={
        'coder': FunctionModelConfig(model='magnitude:role-model', thinking=None),
    })
    send = _platforms(
        None, {'id': 'role-model', 'context_length': 50_000},
        {'id': 'picked', 'context_length': 60_000})
    prime_context_lengths(
        lineup, PROVIDERS, extra=('magnitude:picked', None), transport=send)
    assert model_limit_for('role-model') == 50_000
    assert model_limit_for('picked') == 60_000


@pytest.mark.parametrize('providers', [
    {'deepseek': ProviderDef()},
    {'deepseek': ProviderDef(api_key='k', base_url='http://10.0.0.5/v1')},
], ids=['no key', 'key over plain http'])
def test_a_provider_that_cannot_be_asked_safely_is_not_asked(providers):
    calls: list = []
    prime_context_lengths(
        _lineup(main='deepseek:deepseek-flash', subagent='deepseek:deepseek-flash'),
        providers, transport=_platforms(calls))
    assert calls == []


def test_a_cloud_catalog_without_the_model_does_not_lend_another_ones_window():
    prime_context_lengths(
        _lineup(fallback='deepseek:not-listed'), PROVIDERS,
        transport=_platforms())
    assert model_limit_for('not-listed') == context.DEFAULT_MODEL_LIMIT


def test_a_platform_that_never_answers_does_not_hold_the_run(monkeypatch):
    import threading
    import time

    monkeypatch.setattr(context, 'PROBE_DEADLINE_S', 0.2)
    release = threading.Event()

    def send(url, headers, body):
        if 'deepseek' in url:
            release.wait(10)
        return _platforms()(url, headers, body)

    started = time.monotonic()
    measured = prime_context_lengths(_lineup(), PROVIDERS, transport=send)
    release.set()
    assert time.monotonic() - started < 5
    assert measured == {'magnitude:hf:unsloth/gemma-x': 262_144}


@pytest.mark.parametrize('entry, expected', [
    ({'id': 'm'}, None),
    ({'supported_parameters': ['tools']}, ThinkingSupport(supported=False)),
    ({'supported_parameters': ['reasoning_effort']}, ThinkingSupport(supported=True)),
    ({'reasoning': {'supported_efforts': ['high', 'turbo'], 'mandatory': True}},
     ThinkingSupport(True, frozenset({'high'}), by_default=True, mandatory=True)),
])
def test_what_an_entry_says_about_thinking(entry, expected):
    assert ThinkingSupport.from_models_entry(entry) == expected


# --- thinking: what is sent, and what is budgeted ---------------------------


def _wire_effort(model, setting):
    """The `reasoning_effort` the request would carry (None: not sent)."""
    from openai import Omit
    from pydantic_ai.models import ModelRequestParameters

    settings = {} if setting is None else {'thinking': setting}
    prepared, params = model.prepare_request(settings, ModelRequestParameters())
    effort = model._translate_thinking(prepared or {}, params)
    return None if isinstance(effort, Omit) else effort


@pytest.mark.parametrize('configured, wire, thinks', [
    ('off', 'none', False), ('minimal', 'high', True), ('low', 'high', True),
    ('medium', 'high', True), ('high', 'high', True), ('xhigh', 'high', True),
    (None, None, True),
])
def test_every_level_on_a_model_known_only_from_its_platform(
        configured, wire, thinks):
    """`gemma-x` is in no table: everything here came from `/models`."""
    prime_context_lengths(_lineup(), PROVIDERS, transport=_platforms())
    model = _model_from_name('magnitude:hf:unsloth/gemma-x', None, PROVIDERS)
    setting = thinking_setting(model, configured)
    assert _wire_effort(model, setting) == wire
    assert will_think(model, setting) is thinks


def test_off_on_a_model_with_no_off_switch_asks_for_its_least_and_keeps_room():
    model = _model_from_name(
        'local:Bonsai-27B', None, {'local': ProviderDef(base_url=MAGNITUDE)})
    setting = thinking_setting(model, 'off')
    assert _wire_effort(model, setting) == 'low'
    assert will_think(model, setting) is True


def test_a_platform_that_reports_no_thinking_beats_the_name_table():
    entry = {'id': 'gemma-4-12b-plain', 'supported_parameters': ['tools']}
    prime_context_lengths(
        _lineup(main='magnitude:gemma-4-12b-plain'), PROVIDERS,
        transport=_platforms(None, entry))
    model = _model_from_name('magnitude:gemma-4-12b-plain', None, PROVIDERS)
    assert not supports_thinking(model)
    assert thinking_setting(model, 'high') is None
    assert not will_think(model, None)


def test_off_in_the_config_reaches_the_model_in_a_real_run(home, db, workdir):
    import asyncio

    seen = []

    async def stream(messages, info):
        seen.append(info.model_request_parameters.thinking)
        yield 'ok'

    config = load_config()
    config = replace(config, models=replace(
        config.models, functions={'main': FunctionModelConfig(
            model=None, thinking='off')}))
    model = FunctionModel(stream_function=stream, model_name='gemma-x', profile={
        'supports_thinking': True, 'thinking_enabled_by_default': True})
    asyncio.run(Engine(config=config, db=db).run(
        prompt='hi', workdir=workdir, model=model, emit=lambda e: None))
    assert seen[0] is False


# --- the whole window, and shrinking to a smaller one -----------------------


def _services(db, home, **overrides):
    from codingdude.run_pipeline import RunServices

    config = load_config()
    config = replace(config, models=replace(config.models, **overrides))
    return RunServices(config=config, db=db, config_home=home,
                       extraction_model=lambda: None)


def _say(name, text='ok'):
    def respond(messages, info):
        return ModelResponse(parts=[TextPart(text)])
    return FunctionModel(respond, model_name=name)


def _engine(db, **limits):
    config = load_config()
    return Engine(config=replace(config, models=replace(
        config.models, context_limits=limits)), db=db)


def test_a_smaller_fallback_no_longer_shrinks_the_primary(db, home):
    from codingdude.run_pipeline import failover_names

    engine = _engine(db)
    chain = engine.build_model(main=_say('big'), fallback=_say('small'))
    assert isinstance(chain, FallbackModel)
    cm = context_manager_for(
        _services(db, home, context_limits={'big': 262_144, 'small': 8_000}),
        operator_model_name(chain), chain=failover_names(chain))
    assert cm.model_limit == 262_144


def _long_history(turns: int) -> list:
    history: list = [ModelRequest(parts=[UserPromptPart('the task')])]
    for i in range(turns):
        history += [
            ModelResponse(parts=[ToolCallPart('shell', {'cmd': 'ls'}, f'c{i}')]),
            ModelRequest(parts=[ToolReturnPart('shell', 'r' * 8_000, f'c{i}')]),
        ]
    return [*history, ModelResponse(parts=[TextPart('done')])]


@pytest.mark.parametrize('streamed', [False, True])
async def test_a_failover_to_a_smaller_model_sends_what_fits(db, streamed):
    """100k tokens on a 262k primary that dies; the fallback holds 32k."""
    received: list = []

    def die(messages, info):
        raise ModelAPIError('big', 'down')

    async def die_stream(messages, info):
        raise ModelAPIError('big', 'down')
        yield ''

    def answer(messages, info):
        received.append((messages, info.model_settings))
        return ModelResponse(parts=[TextPart('from small')])

    async def answer_stream(messages, info):
        received.append((messages, info.model_settings))
        yield 'from small'

    events: list = []
    engine = _engine(db, big=262_144, small=32_000)
    engine._failover_sink = events.append
    chain = engine.build_model(
        main=FunctionModel(die, stream_function=die_stream, model_name='big'),
        fallback=FunctionModel(
            answer, stream_function=answer_stream, model_name='small'))
    history = _long_history(50)
    agent = Agent(chain, instructions='be brief',
                  model_settings={'max_tokens': 65_536})
    if streamed:
        async with agent.run_stream('go', message_history=history) as run:
            assert await run.get_output() == 'from small'
    else:
        result = await agent.run('go', message_history=history)
        assert result.output == 'from small'
        # Only the request was trimmed: the run still holds everything.
        assert result.all_messages()[:len(history)] == history

    messages, settings = received[0]
    small = ContextManager(model_limit=32_000)
    size = small.total_tokens(messages)
    assert ContextManager().total_tokens(history) > 90_000
    assert size + settings['max_tokens'] <= 32_000
    assert 'go' in str(messages[-1])
    assert any(e.get('reason') == 'failover to a smaller window' for e in events)


async def test_a_failover_that_fits_is_left_alone(db):
    received: list = []

    def answer(messages, info):
        received.append(messages)
        return ModelResponse(parts=[TextPart('ok')])

    def die(messages, info):
        raise ModelAPIError('big', 'down')

    chain = _engine(db, big=262_144, small=1_000_000).build_model(
        main=FunctionModel(die, model_name='big'),
        fallback=FunctionModel(answer, model_name='small'))
    history = _long_history(5)
    await Agent(chain).run('go', message_history=history)
    assert received[0][:len(history)] == history


async def test_switching_down_compacts_before_the_first_request(home, db, workdir, fixed_cost):
    """A session grown on a large model, continued on a small one."""
    sizes: list[int] = []

    async def stream(messages, info):
        sizes.append(ContextManager().total_tokens(messages))
        yield 'ok'

    window = fixed_cost * 2 + 40_000
    engine = _engine(db, small=window)
    session = db.create_session(workdir, title='t')
    engine._history.persist(session, _long_history(100))
    before = ContextManager().total_tokens(engine._history.load(session))
    assert before > window
    await engine.run(
        prompt='continue', workdir=workdir, session_id=session,
        model=FunctionModel(stream_function=stream, model_name='small'),
        emit=lambda e: None)
    assert (sizes[0] + fixed_cost) * context.UNMEASURED_TOKEN_SCALE < window


async def test_a_failed_summary_does_not_stop_the_run(db, home):
    from codingdude.run_pipeline import HistoryManager

    def die(messages, info):
        raise ModelAPIError('m', 'down')

    cm = ContextManager(model_limit=20_000)
    session = db.create_session(home, title='t')
    history, changed = await HistoryManager(_services(db, home)).maybe_compact(
        _long_history(20), FunctionModel(die, model_name='m'), None, session, cm)
    assert changed
    assert not cm.usage(history).needs_compaction


def test_the_answer_room_is_not_the_whole_output_cap_of_a_cloud_model():
    prime_context_lengths(_lineup(), PROVIDERS, transport=_platforms())
    assert context.thinking_answer_floor('deepseek-flash') == 32_768


def test_an_assumed_correction_never_takes_a_tight_window_away():
    """7,257 of fixed cost in 8,457: tight, but it fits and must run."""
    cm = ContextManager(model_limit=8_457)
    cm.assume_scale()
    assert cm.reserve(7_257) == 1_200
    roomy = ContextManager(model_limit=100_000)
    roomy.assume_scale()
    assert roomy.reserve(10_000) == 70_000


# --- a large window needs a longer wait -------------------------------------


@pytest.mark.parametrize('tokens, seconds', [
    (10_000, 85), (209_000, 582), (1_000_000, 900)])
def test_the_wait_follows_the_prompt(tokens, seconds):
    assert prefill_timeout(tokens) == seconds


async def test_a_large_prompt_raises_the_timeout_and_a_small_one_does_not():
    from types import SimpleNamespace

    from test_runaway_thinking import _Request

    async def bound(text):
        out = await BoundMaxTokens(ContextManager(model_limit=262_144)).prepare_model_request(
            None, _Request(SimpleNamespace(model_name='m'),
                           [ModelRequest(parts=[UserPromptPart(text)])],
                           {'timeout': 300}))
        return out.model_settings['timeout']

    assert await bound('hi') == 300
    assert await bound('x' * 800_000) == 560
