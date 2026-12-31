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
"""An answer that repeats itself is cut off within seconds (R111).

Captured on ticket 374, 2026-12-29: writing a shell command, the local gemma-4-12B
wrote ` /c` for 372 s, until its 32,768-token allowance was gone. Nothing was
thinking and nothing timed out, so no other recovery saw it.
"""

import asyncio
import time

import pytest
from fleet import Fleet, child_model, make_repo, set_to
from pydantic_ai import Agent
from pydantic_ai.messages import TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import (
    DeltaThinkingPart,
    DeltaToolCall,
    FunctionModel,
)

from codingdude.config import load_config
from codingdude.context import ContextManager
from codingdude.engine import Engine
from codingdude.repetition import (
    CHECK_EVERY,
    WINDOW,
    RepeatedAnswer,
    RepetitionWatch,
    repeated_fragment,
)

GEMMA = 'gemma-4-12B-it-qat-UD-Q4_K_XL.gguf'
#: What stops a test whose loop is not cut off.
FAR_TOO_MUCH = 200_000


@pytest.mark.parametrize('fragment', [' /c', 'x', 'Wait, let me check.\n'])
def test_text_that_ends_in_one_fragment_over_and_over_is_seen(fragment):
    text = 'dir /s src | find' + fragment * WINDOW
    found = repeated_fragment(text)
    assert found and found * 2 in fragment * WINDOW


@pytest.mark.parametrize('text', [
    'x' * (WINDOW - 1),
    '\n'.join(f'| row {i} | ok |' for i in range(500)),
    ' /c' * WINDOW + ' and then it went on',
])
def test_text_that_is_short_varied_or_over_it_is_not(text):
    assert repeated_fragment(text) is None


def loop(kind: str):
    """Deltas of one part that never stops repeating itself."""
    for i in range(FAR_TOO_MUCH // 60):
        text = ' /c' * 20
        if kind == 'thinking':
            yield {0: DeltaThinkingPart(content=text)}
        elif kind == 'call':
            yield {0: DeltaToolCall(
                name='shell' if i == 0 else None,
                json_args=('{"command": "dir' if i == 0 else '') + text)}
        else:
            yield text


class Model:
    """Calls `step` once, then loops `times` times, then answers."""

    def __init__(self, kind: str, times: int = 1):
        self.left, self.kind = times, kind
        self.sent = 0
        self.asked: list[tuple[object, int]] = []

        async def respond(messages, info):
            done = sum(isinstance(p, ToolReturnPart)
                       for m in messages for p in m.parts)
            self.asked.append((info.model_request_parameters.thinking, done))
            if not done:
                yield {0: DeltaToolCall(name='step', json_args='{}')}
            elif self.left:
                self.left -= 1
                for delta in loop(self.kind):
                    self.sent += 60
                    yield delta
            else:
                yield 'done'

        self.model = FunctionModel(
            stream_function=respond, model_name=GEMMA,
            profile={'supports_thinking': True})


@pytest.fixture
def engine(db, workdir) -> Engine:
    return Engine(config=load_config(), db=db)


def drive(engine, model, events, steps):
    agent = Agent(model=model.model, model_settings={'thinking': 'medium'})

    @agent.tool_plain
    def step() -> str:
        steps.append(1)
        return 'stepped'

    @agent.tool_plain
    def shell(command: str) -> str:
        raise AssertionError('half a command must never run')

    cm = ContextManager(model_limit=128_000, answer_floor=8_192)
    return asyncio.run(engine._run_agent(
        agent, 'go', [], GEMMA, events.append, [], stream=True, cm=cm,
        on_overflow=lambda exc: None))


@pytest.mark.parametrize('kind', ['text', 'thinking', 'call'])
def test_the_main_agent_is_stopped_and_asked_once_more(engine, kind):
    model, events, steps = Model(kind), [], []
    assert drive(engine, model, events, steps).output == 'done'
    assert model.sent < WINDOW + 2 * CHECK_EVERY
    # From where it was: the step it had taken is not taken again.
    assert steps == [1]
    assert model.asked == [('medium', 0), ('medium', 1), (False, 1)]
    retry, = [e for e in events if e['type'] == 'CONTEXT_RETRY']
    assert '/c' in retry['reason']


def test_a_main_agent_that_does_it_twice_fails_with_the_reason(engine):
    model = Model('text', times=9)
    with pytest.raises(RepeatedAnswer, match='/c'):
        drive(engine, model, [], [])
    assert len(model.asked) == 3, 'one retry, never a loop'


async def test_a_child_is_stopped_and_asked_once_more(tmp_path):
    good = child_model().function
    sent, looped = [0], []

    async def respond(messages, info):
        stuck = 'STUCK' in str(messages[0].parts[-1].content)
        done = any(isinstance(p, ToolReturnPart)
                   for m in messages for p in m.parts)
        if stuck and done and not looped:
            looped.append(1)
            for delta in loop('call'):
                sent[0] += 60
                yield delta
        for i, part in enumerate(good(messages, info).parts):
            if isinstance(part, ToolCallPart):
                yield {i: DeltaToolCall(name=part.tool_name,
                                        json_args=part.args_as_json_str())}
            elif isinstance(part, TextPart):
                yield part.content

    repo = make_repo(tmp_path)
    fleet = Fleet(repo, model=FunctionModel(
        good, stream_function=respond, model_name=GEMMA))
    began = time.monotonic()
    await fleet.run(await fleet.plan('alpha', 'beta'),
                    [set_to('alpha', 2) + '\nSTUCK', set_to('beta', 3)])
    assert looped and sent[0] < WINDOW + 2 * CHECK_EVERY
    assert (fleet.value('alpha'), fleet.value('beta')) == ('2', '3')
    retry, = fleet.of('DELEGATION_RETRY')
    assert '/c' in retry['reason']
    assert time.monotonic() - began < 60


def test_each_part_is_watched_on_its_own():
    """Two short parts that happen to match are not one long loop."""
    from pydantic_ai.messages import PartStartEvent

    watch = RepetitionWatch()
    for i in range(10):
        watch.see(PartStartEvent(index=i, part=TextPart(content='=' * 1_500)))
