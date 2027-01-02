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
"""#505: a message to a working agent is read at its next step, and kept when a
request fails or the run ends first."""

import pytest
from pydantic_ai.exceptions import FallbackExceptionGroup
from pydantic_ai.messages import ToolReturnPart, UserPromptPart
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from codingdude.inbox import Inbox
from codingdude.messages import decode_messages


@pytest.fixture(autouse=True)
def no_backup_model(monkeypatch):
    """A provider key left in the environment by another test arms the engine's
    own backup model, which then answers, or fails, for the scripted one."""
    for key in ('ZAI_API_KEY', 'DEEPSEEK_API_KEY'):
        monkeypatch.delenv(key, raising=False)


def prompts(messages):
    return [p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)]


async def drive(engine, workdir, respond, inbox, backup=None, **kwargs):
    events = []
    model = FunctionModel(stream_function=respond, model_name='scripted')
    if backup:
        model = FallbackModel(
            model, FunctionModel(stream_function=backup, model_name='backup'),
            fallback_on=(TimeoutError,))
    outcome = await engine.run(
        prompt='start', workdir=workdir, emit=events.append, inbox=inbox,
        model=model, **kwargs)
    stored = prompts(decode_messages(engine._db.load_messages(outcome.session_id)))
    return outcome, events, stored


def kinds(events, *names):
    return [(e['type'], e.get('id')) for e in events if e['type'] in names]


READ, STORED = 'USER_MESSAGE_READ', 'USER_MESSAGE_STORED'


async def test_read_with_the_next_request_while_tools_run(engine, workdir):
    inbox, seen = Inbox(), []

    async def respond(messages, info):
        seen.append(prompts(messages))
        if len(seen) == 1:
            inbox.put('m1', 'use tabs')  # comes in while the first answer streams
            yield {0: DeltaToolCall(name='read_file', json_args='{"path": "README.md"}')}
        else:
            assert any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts)
            yield 'tabs then'

    outcome, events, stored = await drive(engine, workdir, respond, inbox)
    assert outcome.output == 'tabs then'
    assert 'use tabs' not in seen[0] and seen[1][-1] == 'use tabs'
    assert stored[-1] == 'use tabs'
    assert kinds(events, READ, STORED) == [(READ, 'm1'), (STORED, 'm1')]
    # The screen puts the message before the text that answers it.
    order = [e.get('delta') or e['type'] for e in events]
    assert order.index(READ) < order.index('tabs then')


async def test_a_message_during_the_final_answer_gets_its_own_turn(engine, workdir):
    inbox, calls = Inbox(), []

    async def respond(messages, info):
        calls.append(prompts(messages)[-1])
        if len(calls) == 1:
            yield 'all '
            inbox.put('m1', 'and the docs')
            yield 'done'
        else:
            yield 'docs done'

    outcome, events, stored = await drive(engine, workdir, respond, inbox)
    assert outcome.output == 'docs done'
    assert calls[1] == 'and the docs' and stored[-1] == 'and the docs'
    assert kinds(events, STORED) == [(STORED, 'm1')]


async def test_a_message_in_a_failed_request_is_read_again(engine, workdir):
    """A model timeout ends the attempt; the worker then runs on from what was
    persisted, which does not have the message."""
    inbox, calls = Inbox(), []

    async def respond(messages, info):
        calls.append(prompts(messages))
        if len(calls) == 1:
            inbox.put('m1', 'use tabs')
            yield {0: DeltaToolCall(name='read_file', json_args='{"path": "README.md"}')}
        elif len(calls) == 2:
            raise TimeoutError('request timed out')
        else:
            yield 'tabs then'

    session = engine._db.create_session(workdir)
    with pytest.raises(Exception, match='timed out'):
        await drive(engine, workdir, respond, inbox, session_id=session)
    _, events, stored = await drive(engine, workdir, respond, inbox, session_id=session)
    assert calls[1].count('use tabs') == 1 and calls[2].count('use tabs') == 1
    assert stored.count('use tabs') == 1
    assert kinds(events, STORED) == [(STORED, 'm1')]


async def test_a_retry_that_kept_the_message_does_not_repeat_it(engine, workdir):
    """The retry after a repeating answer starts from the request itself, which
    already holds the message."""
    inbox, calls = Inbox(), []

    async def respond(messages, info):
        calls.append(prompts(messages))
        if len(calls) == 1:
            inbox.put('m1', 'use tabs')
            yield {0: DeltaToolCall(name='read_file', json_args='{"path": "README.md"}')}
        elif len(calls) == 2:
            for _ in range(4000):
                yield 'the same sentence again and again. '
        else:
            yield 'tabs then'

    outcome, events, stored = await drive(engine, workdir, respond, inbox)
    assert outcome.output == 'tabs then' and len(calls) == 3
    assert calls[2].count('use tabs') == 1 and stored.count('use tabs') == 1
    assert kinds(events, READ, STORED) == [(READ, 'm1'), (STORED, 'm1')]


async def test_a_message_after_the_last_answer_is_never_called_stored(engine, workdir):
    inbox = Inbox()

    async def respond(messages, info):
        yield 'done'

    _, events, stored = await drive(engine, workdir, respond, inbox)
    inbox.put('m1', 'too late')
    assert kinds(events, READ, STORED) == [] and 'too late' not in stored


async def test_the_backup_model_reads_the_message_too(engine, workdir):
    inbox, first, second = Inbox(), [], []

    async def respond(messages, info):
        first.append(prompts(messages))
        if len(first) == 1:
            inbox.put('m1', 'use tabs')
            yield {0: DeltaToolCall(name='read_file', json_args='{"path": "README.md"}')}
        else:
            raise TimeoutError('request timed out')

    async def backup(messages, info):
        second.append(prompts(messages))
        yield 'tabs then'

    outcome, events, stored = await drive(engine, workdir, respond, inbox, backup)
    assert outcome.output == 'tabs then'
    assert second[0].count('use tabs') == 1 and stored.count('use tabs') == 1
    assert kinds(events, READ, STORED) == [(READ, 'm1'), (STORED, 'm1')]


async def test_a_message_survives_when_the_backup_fails_as_well(engine, workdir):
    """The failure then arrives as a group, and nothing was stored: the message
    is still unread for the worker's resume, or for the server's next run."""
    inbox, calls, down = Inbox(), [], [True]

    async def respond(messages, info):
        calls.append(prompts(messages))
        if len(calls) == 1:
            inbox.put('m1', 'use tabs')
            yield {0: DeltaToolCall(name='read_file', json_args='{"path": "README.md"}')}
        elif down[0]:
            raise TimeoutError('request timed out')
        else:
            yield 'tabs then'

    async def backup(messages, info):
        raise TimeoutError('request timed out')
        yield  # pragma: no cover - makes it a generator

    session = engine._db.create_session(workdir)
    with pytest.raises(FallbackExceptionGroup):
        await drive(engine, workdir, respond, inbox, backup, session_id=session)
    down[0] = False
    _, events, stored = await drive(engine, workdir, respond, inbox, backup, session_id=session)
    assert calls[-1].count('use tabs') == 1 and stored.count('use tabs') == 1
    assert kinds(events, STORED) == [(STORED, 'm1')]
