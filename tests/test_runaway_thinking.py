"""Local context overruns: a runaway thinking loop and an estimate that is low.

Measured on session 2bec7ce1 against the local gemma-4-12B (719 completed
requests in the server's own usage log): no answer that finished by itself used
more than 8,083 tokens, and every longer one ran until it hit OUR `max_tokens`
- 25,100, 28,325, 49,256, 51,449, 59,840, 65,536. The prompt was not the cause:
the retry that trimmed the history to 39,593 real tokens ran away again and
spent 49,256. Same log, 380 requests matched to the trace: the server counted a
median 1.24x (max 1.31x) what the estimator had charged.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError, OutputTokenLimitExceeded
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import DeltaThinkingPart, FunctionModel
from pydantic_ai.usage import RequestUsage

from codingdude import context
from codingdude.config import load_config
from codingdude.context import ContextManager
from codingdude.engine import Engine
from codingdude.errors import context_overflow_from
from codingdude.run_pipeline import BoundMaxTokens

GEMMA = 'hf:unsloth/gemma-4-12B-it-qat-GGUF/gemma-4-12B-it-qat-UD-Q4_K_XL.gguf'


@pytest.fixture
def engine(db, workdir) -> Engine:
    return Engine(config=load_config(), db=db)


@pytest.fixture
def gemma_cap():
    context.reset_probe_cache()
    context._PROBED_COMPLETIONS[f'magnitude:{GEMMA}'] = 32_768
    yield
    context.reset_probe_cache()


@dataclass
class _Request:
    model: object
    messages: list
    model_settings: dict | None


def _request(text: str = 'go', *, model: str = GEMMA, **settings):
    return _Request(
        SimpleNamespace(model_name=model),
        [ModelRequest(parts=[UserPromptPart(content=text)])],
        {'max_tokens': 65_536, **settings},
    )


def _history() -> list:
    return [
        ModelRequest(parts=[UserPromptPart(content='earlier')]),
        ModelResponse(parts=[
            ToolCallPart(tool_name='shell', args={'cmd': 'ls'}, tool_call_id='a'),
        ]),
        ModelRequest(parts=[
            ToolReturnPart(tool_name='shell', content='r' * 30_000,
                           tool_call_id='a'),
        ]),
        ModelResponse(parts=[TextPart(content='listed')]),
    ]


# --- never ask for more than the model says it can write --------------------


async def test_a_request_never_asks_past_the_advertised_completion_cap(gemma_cap):
    cm = ContextManager(model_limit=262_144)
    out = await BoundMaxTokens(cm).prepare_model_request(None, _request())
    assert out.model_settings['max_tokens'] == 32_768


async def test_a_model_that_advertises_no_cap_keeps_the_configured_one(gemma_cap):
    cm = ContextManager(model_limit=262_144)
    request = _request(model='deepseek-flash')
    assert await BoundMaxTokens(cm).prepare_model_request(None, request) is request


# --- a runaway is retried without thinking, not with less history -----------


def _run(engine, monkeypatch, respond, *, cm, history, events, stream=False):
    monkeypatch.setattr(engine._history, 'load', lambda session_id: list(history))
    persisted: list = []
    monkeypatch.setattr(
        engine._history, 'persist', lambda s, m: persisted.append(m))
    # The level only reaches a model whose profile says it takes one.
    profile = {'supports_thinking': True}
    model = (
        FunctionModel(stream_function=respond, model_name=GEMMA, profile=profile)
        if stream else FunctionModel(respond, model_name=GEMMA, profile=profile)
    )
    result = asyncio.run(engine._run_agent(
        Agent(model=model, model_settings={'thinking': 'medium'}), 'go',
        history, GEMMA, events.append, [], stream=stream, cm=cm,
        on_overflow=lambda exc: engine._trim_after_overflow(
            'session', SimpleNamespace(cm=cm), exc, events.append,
        ),
    ))
    return result, persisted


def test_a_runaway_is_retried_with_thinking_off_and_the_history_intact(
        engine, monkeypatch):
    seen: list[tuple[object, int]] = []
    events: list[dict] = []

    def respond(messages, info):
        size = sum(len(str(getattr(p, 'content', '')))
                   for m in messages for p in m.parts)
        seen.append((info.model_request_parameters.thinking, size))
        if len(seen) == 1:
            return ModelResponse(
                parts=[ThinkingPart(content='loop ' * 50)], finish_reason='length')
        return ModelResponse(parts=[TextPart(content='done')])

    cm = ContextManager(model_limit=128_000, answer_floor=8_192)
    result, persisted = _run(
        engine, monkeypatch, respond, cm=cm, history=_history(), events=events)

    assert result.output == 'done'
    assert [thinking for thinking, _ in seen] == ['medium', False]
    assert seen[0][1] == seen[1][1], 'a history that fits must not be trimmed'
    assert persisted == [], 'nothing was reclaimed, so nothing is rewritten'
    retry = next(e for e in events if e['type'] == 'CONTEXT_RETRY')
    assert retry['thinking'] == 'off'
    assert retry['cleared_parts'] == 0


def test_a_streamed_runaway_recovers_too(engine, monkeypatch):
    """The UI streams, and a streamed response cannot be retried by a hook."""
    seen: list[object] = []

    async def respond(messages, info):
        seen.append(info.model_request_parameters.thinking)
        if len(seen) == 1:
            yield {0: DeltaThinkingPart(content='loop ' * 50)}
            raise OutputTokenLimitExceeded('Model token limit (49256) exceeded')
        yield 'done'

    cm = ContextManager(model_limit=128_000, answer_floor=8_192)
    result, _ = _run(engine, monkeypatch, respond, cm=cm, history=_history(),
                     events=[], stream=True)
    assert result.output == 'done'
    assert seen == ['medium', False]


def test_a_second_runaway_stands(engine, monkeypatch):
    calls: list[int] = []

    def respond(messages, info):
        calls.append(1)
        return ModelResponse(
            parts=[ThinkingPart(content='loop')], finish_reason='length')

    cm = ContextManager(model_limit=128_000, answer_floor=8_192)
    with pytest.raises(OutputTokenLimitExceeded):
        _run(engine, monkeypatch, respond, cm=cm, history=_history(), events=[])
    assert len(calls) == 2, 'one retry, never a loop'


# --- the provider's own count corrects the estimate -------------------------


async def _observe(cm, *, reported: int, text: str):
    guard = BoundMaxTokens(cm)
    sent = await guard.prepare_model_request(None, _request(text))
    response = ModelResponse(
        parts=[TextPart(content='ok')],
        usage=RequestUsage(input_tokens=reported, output_tokens=5),
    )
    assert await guard.after_model_request(
        None, request_context=sent, response=response) is response


async def test_the_reported_prompt_size_shrinks_the_budget():
    cm = ContextManager(model_limit=128_000, reserved=20_000)
    before = cm.available
    # 80,000 estimated history + 20,000 overhead, counted as 125,000.
    await _observe(cm, reported=125_000, text='x' * 320_000)
    assert cm.token_scale == pytest.approx(1.25)
    assert before == 108_000
    assert cm.available == int(128_000 / 1.25) - 20_000


async def test_the_answer_room_is_measured_in_real_tokens():
    cm = ContextManager(model_limit=131_072, reserved=20_000)
    await _observe(cm, reported=125_000, text='x' * 320_000)
    out = await BoundMaxTokens(cm).prepare_model_request(
        None, _request('x' * 320_000, model='local'))
    assert out.model_settings['max_tokens'] == 131_072 - 125_000


@pytest.mark.parametrize('reported, scale', [(0, 1.0), (40_000, 1.0), (900_000, 1.5)])
async def test_the_correction_only_tightens_and_is_bounded(reported, scale):
    cm = ContextManager(model_limit=128_000, reserved=20_000)
    await _observe(cm, reported=reported, text='x' * 320_000)
    assert cm.token_scale == scale


async def test_a_short_prompt_is_too_small_a_sample():
    cm = ContextManager(model_limit=128_000)
    await _observe(cm, reported=50, text='x' * 80)
    assert cm.token_scale == 1.0


# --- magnitude's own overflow wording ---------------------------------------


def test_magnitudes_overflow_reports_both_numbers():
    """Verbatim from its log; the window was read as the prompt's 400,016."""
    overflow = context_overflow_from(ModelHTTPError(400, GEMMA, {
        'message': 'prompt is too long: 400016 tokens leave no generation '
                   'capacity in a 262144-token context',
        'type': 'invalid_request_error', 'code': 'context_length_exceeded',
    }))
    assert overflow is not None
    assert (overflow.prompt_tokens, overflow.window) == (400_016, 262_144)
