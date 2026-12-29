# CodingDude - a personal coding agent.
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
"""#466: a provider that refuses the request gets ONE trimmed retry.

The failure these pin: `CONTEXT_RESERVED` is an estimate, and when it comes
out low the run died at the provider even though the provider had just said
exactly how much to remove. The retry is bounded to one attempt on purpose —
a second identical refusal means the trim cannot make it fit.
"""

from __future__ import annotations

import asyncio

import pytest
from helpers import OBSERVED_OVERFLOW_BODY
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError, ModelRateLimitError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

from codingdude.config import load_config
from codingdude.context import ContextManager
from codingdude.engine import Engine


def _overflow() -> ModelHTTPError:
    return ModelHTTPError(
        status_code=400, model_name='local-model',
        body=OBSERVED_OVERFLOW_BODY,
    )


def _history(turns: int = 4, chars: int = 4_000) -> list:
    """A history whose bulk is tool returns — the reclaimable shape.

    Canonical triples (prompt, tool call, tool return), because pydantic-ai's
    history validation drops an orphan tool return: a shape the model never
    receives cannot test what the model receives.
    """
    messages: list = []
    for i in range(turns):
        messages.append(ModelRequest(parts=[UserPromptPart(content=f'turn {i}')]))
        messages.append(ModelResponse(parts=[
            ToolCallPart(tool_name='shell', args={'cmd': 'ls'}, tool_call_id=str(i)),
        ]))
        messages.append(ModelRequest(parts=[
            ToolReturnPart(
                tool_name='shell', content='r' * chars, tool_call_id=str(i),
            ),
        ]))
    return messages


class _Recorder:
    def __init__(self) -> None:
        self.sizes: list[int] = []
        self.events: list[dict] = []

    def model(self) -> FunctionModel:
        def respond(messages, info):
            # Content characters on the wire: a size signal the estimator
            # cannot flatter (a message repr truncates, so walk the parts).
            self.sizes.append(sum(
                len(p.content) for m in messages for p in m.parts
                if isinstance(getattr(p, 'content', None), str)
            ))
            if len(self.sizes) == 1:
                raise _overflow()
            return ModelResponse(parts=[TextPart(content='done')])

        return FunctionModel(respond, model_name='local-model')


def _prepared(cm: ContextManager):
    class _Prepared:
        pass

    prepared = _Prepared()
    prepared.cm = cm
    return prepared


@pytest.fixture
def engine(db, workdir) -> Engine:
    return Engine(config=load_config(), db=db)


def test_a_mid_run_retry_does_not_send_the_prompt_twice(engine, monkeypatch):
    """The prompt is already in the stored history by the time a mid-run
    overflow happens (history is persisted after every tool turn), so the retry
    must continue that conversation rather than open a second user turn.

    Without this the model sees the same request twice and redoes the tool work
    it had already done — the retry would cost more, not less.
    """
    from pydantic_ai.messages import UserPromptPart

    seen_prompts: list[int] = []

    def respond(messages, info):
        seen_prompts.append(sum(
            1 for m in messages for p in m.parts
            if isinstance(p, UserPromptPart) and p.content == 'go'
        ))
        if len(seen_prompts) == 1:
            raise _overflow()
        return ModelResponse(parts=[TextPart(content='done')])

    # The asymmetry the bug lives in: attempt 1 is given the session as it stood
    # BEFORE this run, while `_trim_after_overflow` re-reads the session AFTER
    # the prompt and a tool turn were persisted. The tool returns are big enough
    # that a mechanical trim has something to reclaim.
    before = _history(turns=1)
    after = [
        ModelRequest(parts=[UserPromptPart(content='go')]),
        *_history(turns=2, chars=20_000),
    ]
    cm = ContextManager(model_limit=8_000)
    monkeypatch.setattr(engine._history, 'load', lambda session_id: list(after))
    monkeypatch.setattr(engine._history, 'persist', lambda s, m: None)

    agent = Agent(model=FunctionModel(respond, model_name='local-model'))
    result = asyncio.run(engine._run_agent(
        agent, 'go', before, 'local-model', lambda e: None, [],
        persist=lambda msgs: None, stream=False, cm=cm,
        on_overflow=lambda exc: engine._trim_after_overflow(
            'session', _prepared(cm), exc, lambda e: None,
        ),
    ))

    assert result.output == 'done'
    assert len(seen_prompts) == 2, 'one retry'
    assert seen_prompts == [1, 1], (
        f'each attempt must carry the prompt exactly once, got {seen_prompts}'
    )


def test_the_retry_bills_what_the_refused_attempt_spent(engine, monkeypatch):
    """A mid-run overflow has already spent requests; the retry must not hide
    them from the budget (one set of totals, not two halves).

    The shape that matters: attempt 1 completes one request, runs a tool, then
    the second request overflows. Attempt 1's usage is real money.
    """
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.toolsets import FunctionToolset

    def ping() -> str:
        """A no-op tool, so a run can spend a request and ask again."""
        return 'pong'

    steps: list[str] = []

    def respond(messages, info):
        steps.append('call')
        if len(steps) == 1:
            return ModelResponse(parts=[
                ToolCallPart(tool_name='ping', args={}, tool_call_id='1'),
            ])
        if len(steps) == 2:
            raise _overflow()
        return ModelResponse(parts=[TextPart(content='done')])

    cm = ContextManager(model_limit=20_000)
    monkeypatch.setattr(engine._history, 'load', lambda session_id: _history())
    monkeypatch.setattr(engine._history, 'persist', lambda s, m: None)

    agent = Agent(
        model=FunctionModel(respond, model_name='local-model'),
        toolsets=[FunctionToolset([ping])],
    )
    result = asyncio.run(engine._run_agent(
        agent, 'go', _history(), 'local-model', lambda e: None, [],
        persist=lambda msgs: None, stream=False, cm=cm,
        on_overflow=lambda exc: engine._trim_after_overflow(
            'session', _prepared(cm), exc, lambda e: None,
        ),
    ))

    assert result.output == 'done'
    assert len(steps) == 3, 'two requests in attempt 1, one in the retry'
    # Both requests that actually reached the model are billed, not just the
    # retry's: the refused attempt's spend would otherwise vanish from the run.
    assert result.usage.requests == 2, (
        f'expected both model requests billed, got {result.usage.requests}'
    )


def test_one_overflow_is_retried_with_a_trimmed_history(engine, monkeypatch):
    recorder = _Recorder()
    history = _history()
    cm = ContextManager(model_limit=20_000)
    persisted: list[list] = []
    monkeypatch.setattr(
        engine._history, 'load', lambda session_id: list(history),
    )
    monkeypatch.setattr(
        engine._history, 'persist',
        lambda session_id, msgs: persisted.append(msgs),
    )

    agent = Agent(model=recorder.model())
    result = asyncio.run(engine._run_agent(
        agent, 'go', history, 'local-model', recorder.events.append, [],
        persist=lambda msgs: None, stream=False, cm=cm,
        on_overflow=lambda exc: engine._trim_after_overflow(
            'session', _prepared(cm), exc, recorder.events.append,
        ),
    ))

    assert result.output == 'done'
    assert len(recorder.sizes) == 2, 'exactly one retry'
    assert persisted, 'the trimmed history must be persisted for the next turn'
    retry_events = [e for e in recorder.events if e.get('type') == 'CONTEXT_RETRY']
    assert len(retry_events) == 1
    event = retry_events[0]
    assert event['provider_prompt_tokens'] == 153021
    assert event['provider_window'] == 131072
    assert event['cleared_parts'] > 0
    # The retry must ship strictly less than the attempt the provider refused.
    assert recorder.sizes[1] < recorder.sizes[0]
    # ... but not throw the context away: the provider's own numbers say how
    # much to remove, and an estimator-only guess would over-trim. A floor of
    # a quarter keeps this honest rather than flaky.
    assert recorder.sizes[1] >= recorder.sizes[0] / 4


def test_a_second_overflow_propagates_instead_of_looping(engine, monkeypatch):
    """Two refusals mean the trim cannot make it fit — do not spend again."""
    calls: list[int] = []

    def always_overflow(messages, info):
        calls.append(len(messages))
        raise _overflow()

    cm = ContextManager(model_limit=20_000)
    monkeypatch.setattr(engine._history, 'load', lambda session_id: _history())
    monkeypatch.setattr(engine._history, 'persist', lambda s, m: None)

    with pytest.raises(ModelHTTPError):
        asyncio.run(engine._run_agent(
            Agent(model=FunctionModel(always_overflow)), 'go', _history(),
            'local-model', lambda e: None, [], stream=False, cm=cm,
            on_overflow=lambda exc: engine._trim_after_overflow(
                'session', _prepared(cm), exc, lambda e: None,
            ),
        ))

    assert len(calls) == 2, 'one retry, then the error stands'


def test_an_unrelated_provider_error_is_not_retried(engine):
    """A rate limit is not an overflow: trimming would lose context for nothing."""
    calls: list[int] = []

    def rate_limited(messages, info):
        calls.append(len(messages))
        raise ModelRateLimitError(model_name='local-model', message='slow down')

    cm = ContextManager(model_limit=20_000)

    with pytest.raises(ModelRateLimitError):
        asyncio.run(engine._run_agent(
            Agent(model=FunctionModel(rate_limited)), 'go', _history(),
            'local-model', lambda e: None, [], stream=False, cm=cm,
            on_overflow=lambda exc: engine._trim_after_overflow(
                'session', _prepared(cm), exc, lambda e: None,
            ),
        ))

    assert len(calls) == 1


def test_an_overflow_does_not_fail_over_to_the_fallback_model():
    """#466: the fallback swallowed the 400, so the trim never ran.

    Measured on the live chain before this predicate: the proxy injected the
    provider's own 400, the run still said `recovered`, one local request went
    out and `CONTEXT_RETRY` never fired — pydantic-ai's default predicate had
    already re-asked `deepseek-flash` in the cloud. An overflow is a property
    of the request, so it must stay on the model that refused it and reach the
    engine's trim; the control half below pins the behaviour that hid it.
    """
    from pydantic_ai.models.fallback import FallbackModel

    from codingdude.engine import _failover_on

    asked: list[str] = []

    def primary(messages, info):
        asked.append('primary')
        raise _overflow()

    def secondary(messages, info):
        asked.append('secondary')
        return ModelResponse(parts=[TextPart(content='answered by the fallback')])

    def models() -> tuple[FunctionModel, FunctionModel]:
        return (
            FunctionModel(primary, model_name='local-model'),
            FunctionModel(secondary, model_name='cloud-model'),
        )

    chain = FallbackModel(*models(), fallback_on=_failover_on)
    with pytest.raises(ModelHTTPError):
        asyncio.run(Agent(model=chain).run('go'))
    assert asked == ['primary'], (
        f'the refusal must stay on the model that made it, got {asked}'
    )

    # Control: the default predicate turns the same refusal into an escalation,
    # which is precisely what hid the overflow from the engine.
    asked.clear()
    result = asyncio.run(Agent(model=FallbackModel(*models())).run('go'))
    assert result.output == 'answered by the fallback'
    assert asked == ['primary', 'secondary']


def test_the_retry_targets_the_providers_window_not_our_pin(engine, monkeypatch):
    """#466 measured: a pinned 350k planned a 245k trim against a server that
    refused at 131,072 — nothing needed reclaiming, `cleared == 0`, and the
    refusal stood with the retry unable to help.

    The provider has just said no at ITS number, so that is the target; the
    operator's pin only ever decides what we believe beforehand.
    """
    events: list[dict] = []
    calls: list[int] = []

    def respond(messages, info):
        calls.append(1)
        if len(calls) == 1:
            raise _overflow()
        return ModelResponse(parts=[TextPart(content='done')])

    cm = ContextManager(model_limit=350_000)
    # Bigger than the provider's reported prompt on purpose: the bias this
    # pins is the OVERcounting direction (estimated > reported).
    history = _history(turns=12, chars=60_000)
    monkeypatch.setattr(engine._history, 'load', lambda session_id: list(history))
    monkeypatch.setattr(engine._history, 'persist', lambda s, m: None)

    result = asyncio.run(engine._run_agent(
        Agent(model=FunctionModel(respond, model_name='local-model')), 'go',
        history, 'local-model', events.append, [], stream=False, cm=cm,
        on_overflow=lambda exc: engine._trim_after_overflow(
            'session', _prepared(cm), exc, events.append,
        ),
    ))

    assert result.output == 'done'
    retry = next(e for e in events if e.get('type') == 'CONTEXT_RETRY')
    assert retry['provider_window'] == 131_072
    assert retry['target_window'] == 131_072, 'the pin must not set the target'
    assert retry['estimated_after'] < 131_072
    # The estimator OVERcounted here (measured 174,138 against a reported
    # 153,021), so the bias must be allowed below 1 — clamped up to 1 the
    # trim would overshoot the window it was aiming at.
    assert retry['estimate_bias'] < 1.0


def test_an_unreclaimable_history_stands_the_error(engine, monkeypatch):
    """Nothing to reclaim is reported as the original failure (no fake success).

    A single user prompt cannot be touched by the mechanical pass, so the
    honest outcome is the provider's own error — not a retry that resends the
    identical request.
    """
    calls: list[int] = []

    def always_overflow(messages, info):
        calls.append(len(messages))
        raise _overflow()

    history = [ModelRequest(parts=[UserPromptPart(content='ask ' * 2_000)])]
    cm = ContextManager(model_limit=20_000)
    monkeypatch.setattr(engine._history, 'load', lambda session_id: list(history))
    monkeypatch.setattr(engine._history, 'persist', lambda s, m: None)

    with pytest.raises(ModelHTTPError):
        asyncio.run(engine._run_agent(
            Agent(model=FunctionModel(always_overflow)), 'go', history,
            'local-model', lambda e: None, [], stream=False, cm=cm,
            on_overflow=lambda exc: engine._trim_after_overflow(
                'session', _prepared(cm), exc, lambda e: None,
            ),
        ))

    assert len(calls) == 1, 'no retry when the history cannot be reduced'


# --- the other way a window runs out (R111) --------------------------------
#
# `Model token limit (25100) exceeded before any response was generated` on run
# 2bec7ce1fab441fb: the request fitted, the model was given our own clamped
# room, and it spent all of it thinking. No provider number to plan from and
# no answer to trim into - the history is what must give.


def _output_limit():
    from pydantic_ai.exceptions import OutputTokenLimitExceeded

    return OutputTokenLimitExceeded(
        'Model token limit (25100) exceeded before any response was generated.'
        ' Increase the `max_tokens` model setting, or simplify the prompt to'
        ' result in a shorter response that will fit within the limit.',
    )


def test_spending_the_answer_room_is_retried_with_a_trimmed_history(
        engine, monkeypatch):
    events: list[dict] = []
    calls: list[int] = []

    def respond(messages, info):
        calls.append(1)
        if len(calls) == 1:
            raise _output_limit()
        return ModelResponse(parts=[TextPart(content='done')])

    # A thinking model's floor: 32,768 of the 110,375 budget is the answer's.
    cm = ContextManager(model_limit=128_000, reserved=17_625,
                        answer_floor=32_768)
    # Over the target on purpose: a history already under it has nothing to
    # reclaim and the honest answer is the original error (next test).
    history = _history(turns=10, chars=40_000)
    monkeypatch.setattr(engine._history, 'load', lambda session_id: list(history))
    monkeypatch.setattr(engine._history, 'persist', lambda s, m: None)

    result = asyncio.run(engine._run_agent(
        Agent(model=FunctionModel(respond, model_name='local-model')), 'go',
        history, 'local-model', events.append, [], stream=False, cm=cm,
        on_overflow=lambda exc: engine._trim_after_overflow(
            'session', _prepared(cm), exc, events.append,
        ),
    ))

    assert result.output == 'done', 'the retry must reach the model'
    assert len(calls) == 2, 'exactly one retry'
    retry = next(e for e in events if e.get('type') == 'CONTEXT_RETRY')
    assert retry['reason'] == 'output token limit'
    # The target is the guard's own: the budget minus the answer's floor.
    assert retry['answer_floor'] == 32_768
    assert retry['target_history'] == cm.history_target
    assert retry['estimated_after'] <= cm.history_target


def test_a_starved_history_nothing_can_reclaim_stands_the_error(
        engine, monkeypatch):
    """No provider numbers means no bias to plan a trim with, so the honest
    outcome is the original failure - not a second identical request."""
    calls: list[int] = []

    def always_starved(messages, info):
        calls.append(len(messages))
        raise _output_limit()

    history = [ModelRequest(parts=[UserPromptPart(content='ask ' * 2_000)])]
    # No answer floor: a run that is not thinking. One that is gets a retry
    # with thinking off instead (`test_runaway_thinking.py`).
    cm = ContextManager(model_limit=20_000)
    monkeypatch.setattr(engine._history, 'load', lambda session_id: list(history))
    monkeypatch.setattr(engine._history, 'persist', lambda s, m: None)

    from pydantic_ai.exceptions import OutputTokenLimitExceeded

    with pytest.raises(OutputTokenLimitExceeded):
        asyncio.run(engine._run_agent(
            Agent(model=FunctionModel(always_starved)), 'go', history,
            'local-model', lambda e: None, [], stream=False, cm=cm,
            on_overflow=lambda exc: engine._trim_after_overflow(
                'session', _prepared(cm), exc, lambda e: None,
            ),
        ))

    assert len(calls) == 1


def test_a_spent_answer_room_is_not_handed_to_the_fallback_either():
    """Same decision as #466, for the same reason: what failed is the budget
    this run sized, not the endpoint, and handing it to a paid remote model
    hides the failure the trim exists to fix."""
    from pydantic_ai.exceptions import OutputTokenLimitExceeded
    from pydantic_ai.models.fallback import FallbackModel

    from codingdude.engine import _failover_on

    asked: list[str] = []

    def primary(messages, info):
        asked.append('primary')
        raise _output_limit()

    def secondary(messages, info):
        asked.append('secondary')
        return ModelResponse(parts=[TextPart(content='answered by fallback')])

    chain = FallbackModel(
        FunctionModel(primary, model_name='local-model'),
        FunctionModel(secondary, model_name='cloud-model'),
        fallback_on=_failover_on,
    )
    with pytest.raises(OutputTokenLimitExceeded):
        asyncio.run(Agent(model=chain).run('go'))
    assert asked == ['primary'], (
        f'the spent answer room must stay on the model that spent it, got {asked}'
    )


def test_a_failover_is_reported_in_the_trace(engine):
    """A failover is invisible by construction: `FallbackModel` swallows the
    primary's failure and returns the other model's answer, so 29 refused local
    requests read as a slow local model rather than a dead one."""
    from pydantic_ai.models.fallback import FallbackModel

    from codingdude.engine import _failover_on

    events: list[dict] = []
    model = FallbackModel(
        FunctionModel(
            lambda m, i: (_ for _ in ()).throw(
                ModelHTTPError(status_code=500, model_name='local-model'))),
        FunctionModel(lambda m, i: ModelResponse(
            parts=[TextPart(content='answered by the fallback')])),
        fallback_on=lambda exc: _failover_on(exc, engine._note_failover),
    )
    engine._failover_sink = events.append
    try:
        result = asyncio.run(Agent(model=model).run('go'))
    finally:
        engine._failover_sink = None

    assert result.output == 'answered by the fallback'
    failover = [e for e in events if e.get('type') == 'MODEL_FAILOVER']
    assert len(failover) == 1, f'expected one MODEL_FAILOVER, got {events}'
    assert failover[0]['error_type'] == 'ModelHTTPError'
    assert failover[0]['context_overflow'] is False
    assert failover[0]['output_token_limit'] is False


def test_a_failover_outside_a_run_does_not_raise(engine):
    """`build_model` builds the chain once at boot, long before any run
    exists, so the recorder must tolerate having no trace to write to."""
    from codingdude.engine import _failover_on

    engine._failover_sink = None
    assert _failover_on(
        ModelHTTPError(status_code=500, model_name='local-model'),
        engine._note_failover,
    ) is True
