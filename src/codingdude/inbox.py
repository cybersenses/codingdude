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
"""Messages the user sends to a session that is already working (#505).

The agent reads a message with its next model request; the run is not stopped.
pydantic-ai's own queue does the delivery, also for a message that comes in
while the final answer is being written: the agent then takes another turn.

A message counts as `stored` once the model answered a request that held it and
that exchange is persisted. Until then a failed request can still lose it, so
it is offered again to whatever the run does next. What is never stored is the
server's to start a new run with (`server.start_run`).
"""

from collections.abc import Callable
from dataclasses import dataclass

from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import ModelRequest, UserPromptPart


@dataclass
class _Message:
    id: str
    part: UserPromptPart
    enqueue_id: str | None = None  # in the current agent run's own queue
    held: bool = False             # already in the history the run started from
    told: bool = False             # the screen knows the agent is reading it


class Inbox:
    """One worker's unread user messages. Used from the event loop only."""

    def __init__(self) -> None:
        self._open: list[_Message] = []
        self._run = None

    def put(self, message_id: str, text: str) -> None:
        """A message arrived; the running agent, if any, gets it at once."""
        message = _Message(message_id, UserPromptPart(content=text))
        self._open.append(message)
        self._offer(message)

    def attach(self, run, history) -> None:
        """An agent run begins. `history` is what it starts from: a message in
        there was read by an attempt that failed, and is not asked twice."""
        self._run = run
        held = [p for m in history or () if isinstance(m, ModelRequest) for p in m.parts]
        for message in self._open:
            message.held = message.part in held
            if not message.held:
                self._offer(message)

    def detach(self) -> None:
        """The agent run is over; what it did not store waits for the next."""
        self._run = None
        for message in self._open:
            message.enqueue_id, message.held = None, False

    def _offer(self, message: _Message) -> None:
        if self._run is None:
            return
        try:
            message.enqueue_id = self._run.enqueue(message.part)
        except UserError:
            pass  # the run ended just now; the message stays unread

    def _taken(self) -> list[_Message]:
        """Messages that left the queue for a model request."""
        if self._run is None or not self._open:
            return []
        queued = {p.enqueue_id for p in self._run.pending_messages}
        return [m for m in self._open
                if m.held or (m.enqueue_id and m.enqueue_id not in queued)]

    def tell_read(self, emit: Callable[[dict], None]) -> None:
        """Say once which messages the current request holds."""
        for message in self._taken():
            if not message.told:
                message.told = True
                emit({'type': 'USER_MESSAGE_READ', 'id': message.id,
                      'text': message.part.content})

    def settle(self, emit: Callable[[dict], None]) -> None:
        """Call when an answered request has been persisted."""
        self.tell_read(emit)
        for message in self._taken():
            self._open.remove(message)
            emit({'type': 'USER_MESSAGE_STORED', 'id': message.id})
