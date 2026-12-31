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
"""One answer may only think so much (R111).

Qwen4 thought until its whole 32,768-token answer was gone, three times in one
evening of grading, about three minutes each, and then answered without thinking.
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel
from pydantic_ai.usage import RunUsage

from codingdude.config import Config, load_config, models_payload
from codingdude.context import CHARS_PER_TOKEN, ContextManager
from codingdude.engine import Engine
from codingdude.repetition import (
    LOCAL_THINKING_TOKENS,
    Overthinking,
    RepetitionWatch,
    StopRepetition,
    thinking_limit,
)

LOCAL = SimpleNamespace(base_url='http://127.0.0.1:10100/v1')
HOSTED = SimpleNamespace(base_url='https://api.example.com/v1')


def lineup(limit=None):
    return replace(Config.defaults().models, max_thinking_tokens=limit)


def test_only_a_model_on_this_computer_has_a_limit_unasked():
    assert thinking_limit(lineup(), LOCAL) == LOCAL_THINKING_TOKENS
    assert thinking_limit(lineup(), HOSTED) is None
    assert thinking_limit(lineup(500), HOSTED) == 500
    assert thinking_limit(lineup(0), LOCAL) is None, '0 turns it off'
    backed = SimpleNamespace(models=[LOCAL, HOSTED])
    assert thinking_limit(lineup(), backed) == LOCAL_THINKING_TOKENS


def test_the_setting_is_read_and_survives_a_save(home):
    home.mkdir(parents=True)
    (home / 'config.toml').write_text('[models]\nmax_thinking_tokens = 0\n', encoding='utf-8')
    config = load_config(home)
    assert config.models.max_thinking_tokens == 0
    assert models_payload(config)['models']['max_thinking_tokens'] == 0
    (home / 'config.toml').write_text('[models]\nmax_thinking_tokens = -1\n', encoding='utf-8')
    with pytest.raises(ValueError, match='max_thinking_tokens'):
        load_config(home)


class Thinker:
    """Takes a step, thinks for ever once, then answers at length."""

    def __init__(self):
        self.sent, self.asked, self.left = 0, [], 1

        async def respond(messages, info):
            done = sum(isinstance(p, ToolReturnPart) for m in messages for p in m.parts)
            self.asked.append((info.model_request_parameters.thinking, done))
            if not done:
                yield {0: DeltaToolCall(name='step', json_args='{}')}
            elif self.left:
                self.left -= 1
                for i in range(4_000):
                    text = f'Or is it number {i}? '
                    self.sent += len(text)
                    yield {0: DeltaThinkingPart(content=text)}
            else:
                for i in range(1_000):
                    yield f'line {i} of a long answer\n'

        self.model = FunctionModel(stream_function=respond, model_name='thinker',
                                   profile={'supports_thinking': True})


def agent_for(model, steps, **kw):
    agent = Agent(model=model.model, model_settings={'thinking': 'medium'}, **kw)

    @agent.tool_plain
    def step() -> str:
        steps.append(1)
        return 'stepped'

    return agent


LIMIT = 500


def check(model, steps, output):
    assert output.endswith('line 999 of a long answer\n'), 'only thinking is limited'
    assert model.sent < LIMIT * CHARS_PER_TOKEN + 500
    assert steps == [1], 'the step it had taken is not taken again'
    assert model.asked == [('medium', 0), ('medium', 1), (False, 1)]


def test_the_main_agent_goes_on_without_thinking(db, workdir):
    config = replace(load_config(), models=lineup(LIMIT))
    engine, model, events, steps = Engine(config=config, db=db), Thinker(), [], []
    result = asyncio.run(engine._run_agent(
        agent_for(model, steps), 'go', [], 'thinker', events.append, [], stream=True,
        cm=ContextManager(model_limit=128_000, answer_floor=8_192),
        on_overflow=lambda exc: None))
    check(model, steps, result.output)
    retry, = [e for e in events if e['type'] == 'CONTEXT_RETRY']
    assert '500 tokens' in retry['reason'] and retry['thinking'] == 'off'


async def test_a_subagent_goes_on_without_thinking():
    from codingdude.child_run import run_child

    model, steps, reasons = Thinker(), [], []
    result = await run_child(
        agent_for(model, steps, capabilities=[StopRepetition(LIMIT)]), 'go',
        usage=RunUsage(), usage_limits=None, thinking=True, on_retry=reasons.append)
    check(model, steps, result.output)
    assert isinstance(reasons[0], Overthinking)


async def test_the_guards_of_a_subagent_carry_the_limit():
    from codingdude.child_run import child_guards

    guards = await child_guards(lineup(LIMIT), Thinker().model, [], 'p', thinking=True)
    stop, = [g for g in guards if isinstance(g, StopRepetition)]
    assert stop.thinking_tokens == LIMIT


def test_without_a_limit_it_may_think():
    from pydantic_ai.messages import PartStartEvent, ThinkingPart

    watch = RepetitionWatch()
    watch.see(PartStartEvent(index=0, part=ThinkingPart(
        content=' '.join(map(str, range(90_000))))))
