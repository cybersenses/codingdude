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
"""#463: the switchover trim — a target the history has to reach.

The failure these pin: a history grown on a 131k model, then run on an 8k
one. `maybe_compact` used to fire once, summarise once, and hand the result
back however large it still was, so the switch ended at the provider with an
out-of-context refusal. The ladder now re-measures, repeats (bounded) and
finishes with the LLM-free pass, which is what actually lands it.
"""
from __future__ import annotations

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

from codingdude.config import load_config
from codingdude.context import ContextManager
from codingdude.db import Database
from codingdude.run_pipeline import HistoryManager, RunServices


def _reply(calls: list, name: str = 'model', text: str = 'SUMMARY'):
    """A model that records every call and answers with one text part."""
    def respond(messages, info):
        calls.append(name)
        return ModelResponse(parts=[TextPart(text)])

    return FunctionModel(respond, model_name=name)


def _services(home, extraction_model=None) -> RunServices:
    home.mkdir(parents=True, exist_ok=True)
    return RunServices(
        config=load_config(),
        db=Database.connect(home),
        config_home=home,
        extraction_model=lambda: extraction_model,
    )


def _trimmed(events):
    return [e for e in events if isinstance(e, dict)
            and e.get('type') == 'CONTEXT_TRIMMED']


def _tool_history(count: int, chars: int = 4000) -> list:
    """`count` assistant tool turns: small enough to summarise, large in sum."""
    return [
        ModelResponse(parts=[
            ToolReturnPart(tool_name='shell', content='r' * chars, tool_call_id=str(i)),
        ])
        for i in range(count)
    ]


def _user_history(count: int, chars: int = 20_000) -> list:
    return [ModelRequest(parts=[UserPromptPart(content='ask ' * (chars // 4))])
            for _ in range(count)]


async def test_switchover_lands_the_history_under_the_new_budget(home):
    """131k-shaped history, 8k model: the run-start pass must make it fit."""
    calls: list = []
    services = _services(home, extraction_model=_reply(calls))
    manager = HistoryManager(services, compaction_threshold=None)
    cm = ContextManager(model_limit=8_000)
    history = _tool_history(12)          # 12 x ~1000 tokens
    assert cm.usage(history).needs_compaction

    events: list = []
    trimmed, changed = await manager.maybe_compact(
        history, _reply([]), events.append, 'session', cm=cm, traced=events.append,
    )

    assert changed
    assert not cm.usage(trimmed).needs_compaction
    # Bounded to two summary rounds — the keep set is what stays over after
    # the first, so the ladder is allowed exactly one more attempt.
    assert len(calls) == 2
    # Continuity survived: the summary leads and the live turn stays verbatim.
    assert trimmed[0].parts[0].content.startswith(
        '[Earlier conversation, compacted]')
    assert len(trimmed) < len(history)
    report = _trimmed(events)[-1]
    assert report['fits'] is True
    assert report['after_tokens'] < report['before_tokens']
    assert report['window'] == 8_000


async def test_the_summariser_is_the_extraction_model_when_one_is_configured(home):
    """A switch TO a small local model is when its own model digests worst."""
    extraction_calls: list = []
    run_calls: list = []
    services = _services(
        home, extraction_model=_reply(extraction_calls, name='extraction'))
    manager = HistoryManager(services, compaction_threshold=None)
    cm = ContextManager(model_limit=8_000)

    await manager.maybe_compact(
        _tool_history(12), _reply(run_calls, name='run'), None, 'session', cm=cm,
    )

    assert extraction_calls and not run_calls


async def test_it_falls_back_to_the_run_model_without_an_extraction_slot(home):
    run_calls: list = []
    services = _services(home, extraction_model=None)
    manager = HistoryManager(services, compaction_threshold=None)
    cm = ContextManager(model_limit=8_000)

    await manager.maybe_compact(
        _tool_history(12), _reply(run_calls, name='run'), None, 'session', cm=cm,
    )

    assert run_calls


async def test_an_unreclaimable_history_is_reported_not_silently_dropped(home):
    """A prompt bigger than the window says so, instead of looking like a no-op.

    Two turns whose user prompts alone exceed the budget: the ladder has
    nothing summarisable (a two-message history is below its floor), and
    `mechanical_compact` may not touch user intent. Returning "unchanged" is
    correct — but the trace must carry the verdict, otherwise the operator's
    next signal is a provider 400.
    """
    calls: list = []
    services = _services(home, extraction_model=_reply(calls))
    manager = HistoryManager(services, compaction_threshold=None)
    cm = ContextManager(model_limit=8_000)
    history = _user_history(2, chars=40_000)
    assert cm.usage(history).needs_compaction

    events: list = []
    trimmed, changed = await manager.maybe_compact(
        history, _reply([]), None, 'session', cm=cm, traced=events.append,
    )

    assert not changed
    assert trimmed == history
    assert not calls                     # nothing summarisable
    report = _trimmed(events)[-1]
    assert report['fits'] is False
    assert report['after_tokens'] == report['before_tokens']


async def test_a_history_that_fits_is_left_alone(home):
    calls: list = []
    services = _services(home, extraction_model=_reply(calls))
    manager = HistoryManager(services, compaction_threshold=None)
    cm = ContextManager(model_limit=200_000)
    history = _tool_history(3)

    events: list = []
    trimmed, changed = await manager.maybe_compact(
        history, _reply([]), None, 'session', cm=cm, traced=events.append,
    )

    assert not changed
    assert trimmed == history
    assert not calls
    assert not _trimmed(events)


async def test_an_unpriced_run_still_trims(home):
    """No cm, legacy char threshold only: one round, never an infinite loop."""
    calls: list = []
    services = _services(home, extraction_model=_reply(calls))
    manager = HistoryManager(services, compaction_threshold=1000)

    trimmed, changed = await manager.maybe_compact(
        _tool_history(6), _reply([]), None, 'session', cm=None,
    )

    assert changed
    assert len(calls) == 1
    assert len(trimmed) < 6
