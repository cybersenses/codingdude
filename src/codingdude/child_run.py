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
"""One subagent run that a stuck answer cannot hold open (R111).

The main agent recovers from a runaway thinking loop in `Engine._run_agent`: the
run goes on once, with thinking off and its history intact. A child is a plain
`agent.run` nobody watches, so it needs the same recovery and one thing more.
Its answers are not streamed: the client's timeout covers a whole answer, and
the OpenAI client resends a timed-out request twice by itself, so a runaway at a
300 s timeout held its slot for 900 s and was never seen as one.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from pydantic_ai import capture_run_messages
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.settings import ModelSettings

from .repetition import RepeatedAnswer, StopRepetition, thinking_limit

logger = logging.getLogger(__name__)

#: Seconds one answer may take, the client's own resends included. The number
#: is the request timeout these agents already had; a prompt that needs longer
#: just to be read gets that (`run_pipeline.prefill_timeout`).
ANSWER_DEADLINE_S = 300.0


class StuckAnswer(RuntimeError):
    """The model was still busy with one answer when its time was up."""


class AnswerLimits(AbstractCapability[Any]):
    """What one answer may cost: `max_tokens`, and `ANSWER_DEADLINE_S` in all.

    Cancelling closes the connection, which is what tells a local server to stop
    generating an answer nobody will read.
    """

    id: str | None = 'answer_limits'

    def __init__(self, max_tokens: int | None = None, cm=None) -> None:
        self._max_tokens = max_tokens
        self._cm = cm

    def get_model_settings(self):
        return ModelSettings(max_tokens=self._max_tokens) if self._max_tokens else None

    async def wrap_model_request(self, ctx, *, request_context, handler):
        from .run_pipeline import prefill_timeout

        seconds = ANSWER_DEADLINE_S
        if self._cm is not None:
            seconds = max(seconds, prefill_timeout(
                self._cm.reserved
                + self._cm.total_tokens(request_context.messages)))
        deadline = asyncio.timeout(seconds)
        try:
            async with deadline:
                return await handler(request_context)
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            raise StuckAnswer(
                f'no complete answer within {seconds:g} s') from exc


async def child_guards(models, model, toolsets, prompt: str, *,
                       thinking) -> list:
    """The main agent's context guard, sized for this child, plus `AnswerLimits`
    and `StopRepetition`.

    The guard compacts a history that outgrows the child's window and holds an
    answer to the room that is left. The size asked for is the configured one,
    or else the cap the model advertises; a model with neither is not told one.
    `thinking` is the setting the child sends.
    """
    from .context import completion_limit_for
    from .run_pipeline import (
        context_capabilities,
        one_shot_context_manager,
        operator_model_name,
    )
    from .tooloverhead import tool_schema_tokens

    name = operator_model_name(model)
    cm = one_shot_context_manager(models, model, thinking=thinking)
    overhead = await tool_schema_tokens(toolsets, model, cm)
    cm.reserve(cm.estimate_tokens(prompt) + overhead.tokens)
    return [
        AnswerLimits(
            getattr(models, 'max_tokens', None) or completion_limit_for(name),
            cm),
        StopRepetition(thinking_limit(models, model)),
        *context_capabilities(
            cm, per_request=getattr(models, 'compact_per_request', True)),
    ]


def unanswered(messages) -> list:
    """What a run had said and done up to the request that got no answer."""
    from pydantic_ai.messages import ModelResponse

    history = list(messages)
    while history and isinstance(history[-1], ModelResponse):
        history.pop()  # the answer that never became one
    return history


@contextmanager
def _kept(seen: list):
    """Leave in `seen` what one run said and did, also when it fails."""
    with capture_run_messages() as messages:
        try:
            yield
        finally:
            if messages:
                seen[:] = messages


def said_so_far(messages) -> str:
    """The last thing a run is known to have said - its findings, when the run
    was cut off before a final answer (#502).

    A delegation aborted at its request budget has returned nothing at all,
    though its transcript holds every finding it had reached. The last text
    block the model produced is that answer's best available form.
    """
    from pydantic_ai.messages import ModelResponse, TextPart

    for message in reversed(list(messages or [])):
        if not isinstance(message, ModelResponse):
            continue
        texts = [
            part.content for part in getattr(message, 'parts', ())
            if isinstance(part, TextPart) and part.content
        ]
        if texts:
            return '\n'.join(texts).strip()
    return ''


async def run_child(agent, prompt: str, *, usage, usage_limits, thinking: bool,
                    on_retry: Callable[[Exception], None] | None = None,
                    message_history: list | None = None,
                    seen: list | None = None):
    """`agent.run`, continued once when an answer gets stuck.

    Stuck is an answer past its deadline, one that only repeats itself, or a
    thinking model that spent its whole allowance and said nothing. The run goes on from the request that was
    never answered, so tool calls already made are not made again, and without
    thinking when it was on: asked the same way, a runaway runs away again. One
    accumulator and one set of limits cover both attempts. A second stuck answer
    stands, and so does any other failure.

    `seen` receives every message, however the run ends. A caller's own
    `capture_run_messages` stays empty: only the innermost one is filled.
    """
    from .errors import output_token_limit_from

    seen = [] if seen is None else seen
    with _kept(seen):
        try:
            return await agent.run(prompt, message_history=message_history,
                                   usage=usage, usage_limits=usage_limits)
        except Exception as exc:
            if not (isinstance(exc, (StuckAnswer, RepeatedAnswer))
                    or (thinking and output_token_limit_from(exc))):
                raise
            logger.warning('subagent %s: %s; continuing%s', agent.name, exc,
                           ' with thinking off' if thinking else '')
            if on_retry is not None:
                on_retry(exc)
    history = unanswered(seen)
    with _kept(seen):
        return await agent.run(
            None if history else prompt, message_history=history or None,
            usage=usage, usage_limits=usage_limits,
            model_settings={'thinking': False} if thinking else None)
