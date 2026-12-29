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
"""Stop an answer that has started repeating itself (R111).

A model can fall into writing one short fragment for ever, in its text, its
thinking or the arguments of a tool call. It is busy, so no timeout sees it, and
left alone it ends when its whole allowance is spent. Watched while it streams
it is over within seconds.
"""

from __future__ import annotations

from collections.abc import AsyncIterable
from typing import Any

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import (
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolCallPartDelta,
)

#: Characters at the end of a part that must be nothing but the fragment. No
#: file of this repository and none of 460 logged answer parts comes near it.
WINDOW = 2_000
#: The longest fragment looked for, so it occurs ten times or more.
MAX_FRAGMENT = 200
#: New characters between two looks; one look costs about 0.1 ms.
CHECK_EVERY = 200


class RepeatedAnswer(RuntimeError):
    """The model wrote the same fragment over and over and was stopped."""


def repeated_fragment(text: str) -> str | None:
    """The fragment `text` ends in when its last `WINDOW` is nothing else."""
    if len(text) < WINDOW:
        return None
    tail = text[-WINDOW:]
    for size in range(1, MAX_FRAGMENT + 1):
        if tail[size:] == tail[:-size]:
            return tail[:size]
    return None


def _new_text(event: Any) -> str:
    """What `event` adds to the part it belongs to."""
    if isinstance(event, PartStartEvent):
        part = event.part
        if isinstance(part, (TextPart, ThinkingPart)):
            return part.content or ''
        if isinstance(part, ToolCallPart) and isinstance(part.args, str):
            return part.args
    elif isinstance(event, PartDeltaEvent):
        delta = event.delta
        if isinstance(delta, (TextPartDelta, ThinkingPartDelta)):
            return delta.content_delta or ''
        if isinstance(delta, ToolCallPartDelta) and isinstance(delta.args_delta, str):
            return delta.args_delta
    return ''


class RepetitionWatch:
    """Feed it the events of one answer; it raises when a part repeats itself."""

    def __init__(self) -> None:
        self._tails: dict[int, str] = {}
        self._unseen: dict[int, int] = {}

    def see(self, event: Any) -> None:
        text = _new_text(event)
        if not text:
            return
        index = event.index
        if isinstance(event, PartStartEvent):
            self._tails[index], self._unseen[index] = '', 0
        self._tails[index] = (self._tails.get(index, '') + text)[-WINDOW:]
        self._unseen[index] = self._unseen.get(index, 0) + len(text)
        if self._unseen[index] < CHECK_EVERY:
            return
        self._unseen[index] = 0
        fragment = repeated_fragment(self._tails[index])
        if fragment is not None:
            raise RepeatedAnswer(
                f'the answer was only repeating {fragment[:40]!r} and was stopped')


class StopRepetition(AbstractCapability[Any]):
    """`RepetitionWatch` for a run nobody streams. It makes the run stream."""

    id: str | None = 'stop_repetition'

    async def wrap_run_event_stream(
        self, ctx, *, stream: AsyncIterable[Any],
    ) -> AsyncIterable[Any]:
        watch = RepetitionWatch()
        async for event in stream:
            watch.see(event)
            yield event
