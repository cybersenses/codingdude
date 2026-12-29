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
"""A subagent whose answer runs away costs one answer, not the fan-out.

Measured on the fan-out probe (#487, 2026-12-29) against the local gemma-4-12B:
two of three runs were stopped at 15 minutes with children still working. A
child is not streamed, so its 300 s client timeout covered a whole answer, and
the OpenAI client resends a timed-out request twice by itself: one runaway held
a slot for 900 s, asking the same question the same way each time.
"""

import asyncio
import re
import time

import pytest
from fleet import Fleet, child_model, make_repo, set_to, streamed
from pydantic_ai import Agent
from pydantic_ai.exceptions import OutputTokenLimitExceeded
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage

from codingdude import child_run
from codingdude.child_run import StuckAnswer, run_child

#: A level only reaches a model known to take one, which goes by the name.
GEMMA = 'gemma-4-12B-it-qat-UD-Q4_K_XL.gguf'


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path)


@pytest.fixture
def short_deadline(monkeypatch):
    monkeypatch.setattr(child_run, 'ANSWER_DEADLINE_S', 0.5)
    monkeypatch.setattr(
        'codingdude.run_pipeline.prefill_timeout', lambda tokens: 0)


def runaway() -> ModelResponse:
    return ModelResponse(parts=[ThinkingPart(
        content=' '.join(f'loop{i}' for i in range(700)))],
                         finish_reason='length',
                         usage=RequestUsage(input_tokens=10, output_tokens=700))


class Trouble:
    """The fleet's child model, except that a task saying `STUCK` misbehaves
    once it has done its work: `how` is `loop` or `hang`, `times` how often."""

    def __init__(self, how: str, times: int = 1):
        self.how, self.left = how, times
        self.asked: list[tuple[bool, object, int]] = []
        good = child_model().function

        async def respond(messages, info):
            stuck = 'STUCK' in str(messages[0].parts[-1].content)
            done = sum(isinstance(p, ToolReturnPart)
                       for m in messages for p in m.parts)
            self.asked.append(
                (stuck, info.model_request_parameters.thinking, done))
            if stuck and done and self.left:
                self.left -= 1
                if self.how == 'hang':
                    await asyncio.sleep(60)
                return runaway()
            return good(messages, info)

        self.model = FunctionModel(
            respond, stream_function=streamed(respond), model_name=GEMMA, profile={
                'supports_thinking': True, 'thinking_enabled_by_default': True})

    def stuck_requests(self):
        return [(thinking, done) for stuck, thinking, done in self.asked if stuck]


async def _fan_out(repo, trouble, **kw):
    fleet = Fleet(repo, model=trouble.model, thinking='low', **kw)
    began = time.monotonic()
    text = await fleet.run(await fleet.plan('alpha', 'beta'),
                           [set_to('alpha', 2) + '\nSTUCK', set_to('beta', 3)])
    return fleet, text, time.monotonic() - began


@pytest.mark.parametrize('how', ['loop', 'hang'])
async def test_a_stuck_child_goes_on_without_thinking_from_where_it_was(
        repo, short_deadline, how):
    trouble = Trouble(how)
    fleet, _, _ = await _fan_out(repo, trouble)
    assert (fleet.value('alpha'), fleet.value('beta')) == ('2', '3')
    # The command it had already run is not run again: `done` stays at 1.
    assert trouble.stuck_requests() == [('low', 0), ('low', 1), (False, 1)]
    retry, = fleet.of('DELEGATION_RETRY')
    assert retry['thinking'] == 'off'
    assert retry['delegation_id'] in {
        e['delegation_id'] for e in fleet.of('DELEGATION_COMPLETED')}


@pytest.mark.parametrize('how', ['loop', 'hang'])
async def test_a_child_that_stays_stuck_ends_alone(repo, short_deadline, how):
    trouble = Trouble(how, times=99)
    fleet, text, took = await _fan_out(repo, trouble)
    assert (fleet.value('alpha'), fleet.value('beta')) == ('1', '3')
    assert len(trouble.stuck_requests()) == 3, 'one retry, never a loop'
    assert took < 30
    assert re.search('StuckAnswer|OutputTokenLimitExceeded', text)


async def test_the_other_children_do_not_wait_for_a_stuck_one(
        repo, short_deadline):
    trouble = Trouble('hang', times=99)
    fleet = Fleet(repo, model=trouble.model, thinking='low', max_parallel=1)
    await fleet.run(await fleet.plan('alpha', 'beta', 'gamma'),
                    [set_to('alpha', 2) + '\nSTUCK', set_to('beta', 3),
                     set_to('gamma', 4)])
    assert (fleet.value('beta'), fleet.value('gamma')) == ('3', '4')


async def test_a_single_delegation_recovers_too(repo, short_deadline):
    trouble = Trouble('loop')
    fleet = Fleet(repo, model=trouble.model, thinking='low')
    text = await fleet.tools['delegate'].function(
        fleet.ctx, set_to('alpha', 2) + '\nSTUCK', write=True,
        files_in_scope=['src/alpha.py'])
    assert 'set alpha to 2' in text
    # Both attempts are charged: the runaway's 700 tokens were spent.
    assert fleet.ctx.usage.output_tokens >= 700


@pytest.mark.parametrize(('advertised', 'configured', 'sent'), [
    (32_768, None, 32_768), (32_768, 4_096, 4_096), (None, 4_096, 4_096),
    (None, None, None)])
async def test_a_child_asks_for_no_more_than_the_model_can_write(
        monkeypatch, advertised, configured, sent):
    """Without a `max_tokens` a local server writes until its window is full."""
    from types import SimpleNamespace

    from codingdude import context

    monkeypatch.setattr(context, '_PROBED_COMPLETIONS',
                        {f'local:{GEMMA}': advertised} if advertised else {})
    seen = []

    def respond(messages, info):
        seen.append((info.model_settings or {}).get('max_tokens'))
        return ModelResponse(parts=[TextPart(content='ok')])

    model = FunctionModel(respond, stream_function=streamed(respond), model_name=GEMMA)
    models = SimpleNamespace(
        main='x:other', max_tokens=configured, context_limit=None,
        context_limits={}, compact_per_request=True)
    guards = await child_run.child_guards(models, model, [], 'go', thinking=False)
    await run_child(Agent(model, capabilities=guards), 'go', usage=RunUsage(),
                    usage_limits=None, thinking=False)
    assert seen == [sent]



@pytest.mark.parametrize(('level', 'recovers'), [(None, True), (False, False)])
async def test_a_level_left_unset_is_not_thinking_switched_off(
        repo, level, recovers):
    """Seen on the wire: gemma still thinks when it is sent no level at all."""
    trouble = Trouble('loop')
    fleet = Fleet(repo, model=trouble.model, thinking=level)
    await fleet.run(await fleet.plan('alpha', 'beta'),
                    [set_to('alpha', 2) + '\nSTUCK', set_to('beta', 3)])
    assert (fleet.value('alpha') == '2') is recovers

async def test_a_prompt_that_takes_long_to_read_gets_longer(monkeypatch):
    """200,000 tokens took gemma up to 360 s before its first word."""
    from types import SimpleNamespace

    monkeypatch.setattr(child_run, 'ANSWER_DEADLINE_S', 0.2)
    monkeypatch.setattr('codingdude.run_pipeline.prefill_timeout',
                        lambda tokens: tokens / 10_000)

    async def respond(messages, info):
        await asyncio.sleep(0.6)
        return ModelResponse(parts=[TextPart(content='ok')])

    model = FunctionModel(respond, stream_function=streamed(respond), model_name=GEMMA)
    models = SimpleNamespace(
        main='x:other', max_tokens=None, context_limit=None,
        context_limits={}, compact_per_request=True)
    guards = await child_run.child_guards(models, model, [], 'go', thinking=False)
    agent = Agent(model, capabilities=guards)
    result = await run_child(agent, 'word ' * 40_000, usage=RunUsage(),
                             usage_limits=None, thinking=False)
    assert result.output == 'ok'
    with pytest.raises(StuckAnswer):
        await run_child(agent, 'go', usage=RunUsage(), usage_limits=None,
                        thinking=False)


# --- the runner itself ------------------------------------------------------


def _agent(respond, **kw):
    model = FunctionModel(respond, stream_function=streamed(respond),
                          profile={'supports_thinking': True})
    return Agent(model, capabilities=[child_run.AnswerLimits()], **kw)


async def test_an_answer_cut_off_without_thinking_is_not_asked_again():
    """The same request again would hit the same wall."""
    calls = []

    def respond(messages, info):
        calls.append(1)
        return runaway()

    with pytest.raises(OutputTokenLimitExceeded):
        await run_child(_agent(respond), 'go', usage=RunUsage(),
                        usage_limits=None, thinking=False)
    assert len(calls) == 1


async def test_any_other_failure_is_not_retried(short_deadline):
    calls = []

    def respond(messages, info):
        calls.append(1)
        raise RuntimeError('the model endpoint went away')

    with pytest.raises(RuntimeError, match='endpoint'):
        await run_child(_agent(respond), 'go', usage=RunUsage(),
                        usage_limits=None, thinking=True)
    assert len(calls) == 1


async def test_a_stop_is_a_stop(short_deadline):
    """Cancelling the run must not be mistaken for a stuck answer."""
    async def respond(messages, info):
        await asyncio.sleep(60)

    task = asyncio.create_task(run_child(
        _agent(respond), 'go', usage=RunUsage(), usage_limits=None,
        thinking=True))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_the_deadline_ends_the_clients_own_resending(short_deadline):
    """Over a real socket: the OpenAI client resends a timeout twice, silently."""
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    asked, hung_up = [], []

    async def never_answers(reader, writer):
        asked.append(await reader.readuntil(b'\r\n\r\n'))
        while await reader.read(65_536):
            pass
        hung_up.append(1)
        writer.close()

    server = await asyncio.start_server(never_answers, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    model = OpenAIChatModel('local', provider=OpenAIProvider(
        openai_client=AsyncOpenAI(
            api_key='x', base_url=f'http://127.0.0.1:{port}/v1')))
    agent = Agent(model, model_settings={'timeout': 30},
                  capabilities=[child_run.AnswerLimits()])
    began = time.monotonic()
    with pytest.raises(StuckAnswer):
        await run_child(agent, 'go', usage=RunUsage(), usage_limits=None,
                        thinking=False)
    assert time.monotonic() - began < 10
    await asyncio.sleep(0.2)
    assert len(asked) == 2, 'one retry of ours, none of the client'
    assert len(hung_up) == 2, 'the server is told, so it can stop generating'
    server.close()


# --- the reviewer of the assembled change waits for no one either -----------


async def test_a_stuck_grader_still_gives_a_grade(repo, db, short_deadline):
    from pydantic_ai.messages import ToolCallPart

    from codingdude.evaluator import WorkEvaluator

    asked = []

    async def respond(messages, info):
        asked.append(info.model_request_parameters.thinking)
        if len(asked) == 1:
            await asyncio.sleep(60)
        if any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts):
            return ModelResponse(parts=[TextPart(content='done')])
        return ModelResponse(parts=[ToolCallPart(
            tool_name='submit_verdict',
            args={'verdict': 'PASS', 'findings': [], 'summary': 'as claimed'})])

    grader = WorkEvaluator(
        db=db, workdir=repo, db_session=db.create_session(repo), thinking='low',
        model=FunctionModel(respond, stream_function=streamed(respond), model_name=GEMMA,
                            profile={'supports_thinking': True}))
    fleet = Fleet(repo, grader=grader)
    await fleet.run(await fleet.plan('alpha', 'beta'),
                    [set_to('alpha', 2), set_to('beta', 3)])
    assert [e['verdict'] for e in fleet.of('CONSOLIDATION_GRADED')] == ['PASS']
    assert asked[:2] == ['low', False]


@pytest.mark.parametrize('stuck_first', [False, True])
async def test_a_grader_out_of_budget_is_asked_on_what_it_has_seen(
        tmp_path, db, stuck_first):
    """Live, ticket 378: after 30 requests the last question went out alone, and
    the verdict was "no tool results, diff or ticket were provided"."""
    from types import SimpleNamespace

    from helpers import scripted
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    from codingdude.evaluator import WorkEvaluator

    (tmp_path / 'a.py').write_text('SEEN_IN_THE_FILE = 1\n')
    asked = []

    def fn(messages, info):
        asked.append(str(messages))
        if 'read_file' not in [t.name for t in info.function_tools]:
            return ModelResponse(parts=[ToolCallPart(tool_name='submit_verdict', args={
                'verdict': 'PASS', 'findings': [], 'summary': 's'})])
        if stuck_first and len(asked) == 2:
            raise StuckAnswer('stuck')
        return ModelResponse(parts=[ToolCallPart(tool_name='read_file', args={'path': 'a.py'})])

    grader = WorkEvaluator(db, tmp_path, scripted(fn),
                           delegation_config=SimpleNamespace(max_requests=4))
    record = await grader._grading_session('evaluator', 'i', 'THE TICKET AND THE DIFF')
    assert record.get('verdict') == 'PASS', record
    last = next(a for a in asked if 'You cannot look any further' in a)
    assert 'THE TICKET AND THE DIFF' in last and 'SEEN_IN_THE_FILE' in last
