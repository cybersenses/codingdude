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

# Verbatim from the local server for a 153k-token prompt on a 131,072 window.
OVERFLOW_BODY = {
    'type': 'invalid_request_error',
    'message': (
        'request exceeds the context window: prompt (153021 tokens) leaves '
        'no room to answer in the context (131072); requests are never '
        'truncated'
    ),
}


def _overflow() -> ModelHTTPError:
    return ModelHTTPError(
        status_code=400, model_name='local-model', body=OVERFLOW_BODY,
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
