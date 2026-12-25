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
"""Engine seam: the reserve charges the whole request, and refuses the impossible.

R106 #462. The measured failure: a five-word prompt with 3,586 tokens of
history went out as 45,291 tokens against a 40,960 window, 250 ms after
RUN_STARTED, because the reserve charged the instructions (9,921) and not the
~31.8k of tool schemas that ride every request with them.
"""

import pytest
from helpers import say, scripted

from codingdude.context import ContextManager
from codingdude.errors import ContextWindowExceeded


def reserved_event(events: list[dict]) -> dict:
    return next(e for e in events if e.get('type') == 'CONTEXT_RESERVED')


async def test_the_reserve_charges_the_tool_schemas_too(engine, workdir):
    events: list[dict] = []

    await engine.run(
        prompt='hi', workdir=workdir, model=scripted(say('ok')),
        emit=events.append,
    )

    reserved = reserved_event(events)
    assert reserved['tool_count'] > 0
    assert reserved['tool_tokens'] > 0
    # The whole request is what gets charged, not one of its halves.
    assert reserved['overhead_tokens'] == (
        reserved['instructions_tokens'] + reserved['tool_tokens']
    )


async def test_a_request_that_cannot_fit_is_refused_before_it_is_sent(
    engine, workdir, monkeypatch,
):
    """Fixed cost filling the window: no history size makes the request fit."""
    def must_not_be_called(messages, info):
        raise AssertionError('a request that cannot fit must never be sent')

    monkeypatch.setattr(
        engine._history, 'context_manager',
        lambda name, chain=(), thinking_on=False: ContextManager(
            model_limit=2_000, compact_at=0.80,
        ),
    )

    with pytest.raises(ContextWindowExceeded) as excinfo:
        await engine.run(
            prompt='hi', workdir=workdir, model=scripted(must_not_be_called),
        )

    error = excinfo.value
    assert error.model_limit == 2_000
    assert error.instructions_tokens + error.tool_tokens >= error.model_limit
    assert error.tool_count > 0
    message = str(error)
    assert 'tool schemas' in message
    assert 'raise the model' in message
    assert '#464' in message
