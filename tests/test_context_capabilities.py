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
"""R91 #337: per-request context guard + prompt caching capabilities.

The run-start-only compaction (HistoryManager.maybe_compact) could not stop
mid-run growth: a long tool loop reached a 1.2M-token request and providers
400'd it (deepseek-flash incident). The guard here runs before EVERY model
request via pydantic-ai's ProcessHistory capability.
"""
from __future__ import annotations

import pytest
from pydantic_ai import Agent
from pydantic_ai.capabilities import Caching, ProcessHistory
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel

from codingdude.context import CLEARED_STUB, ContextManager
from codingdude.run_pipeline import PromptAssembler, context_capabilities


class FakePart:
    def __init__(self, content: str, part_kind: str = "text"):
        self.content = content
        self.part_kind = part_kind


class FakeMsg:
    def __init__(self, *parts):
        self.parts = list(parts)


def _over_limit_history(cm: ContextManager) -> list:
    old = [FakeMsg(FakePart("r" * 4000, "tool-return")) for _ in range(5)]
    recent = [FakeMsg(FakePart(f"turn {i}")) for i in range(10)]
    return old + recent


def _events(traced):
    return [e for e in traced if isinstance(e, dict) and e.get("type") == "CONTEXT_COMPACTED"]


def _collector(traced):
    """Engine passes `traced` (a callable); tests collect into a list."""
    def collect(event):
        traced.append(event)
    return collect


def test_capabilities_compact_over_limit_and_emit_event():
    cm = ContextManager(model_limit=6_000)
    traced: list = []
    caps = context_capabilities(cm, _collector(traced))
    assert caps, "guard disabled"
    processor = caps[0].processor
    history = _over_limit_history(cm)
    compacted = processor(list(history))
    assert "[earlier tool result cleared" in compacted[0].parts[0].content
    assert compacted[5:] == history[5:]
    events = _events(traced)
    assert len(events) == 1
    assert events[0]["cleared"] == 3  # budget walk, see test_context.py
    assert events[0]["before_tokens"] > events[0]["after_tokens"]


def test_capabilities_under_limit_is_identity():
    cm = ContextManager(model_limit=100_000)
    traced: list = []
    caps = context_capabilities(cm, traced)
    processor = caps[0].processor
    history = [FakeMsg(FakePart("small"))]
    assert processor(list(history)) == history
    assert _events(traced) == []


def test_capabilities_fail_open_when_accounting_raises():
    class BrokenCM:
        def usage(self, messages):
            raise RuntimeError("estimator exploded")

    traced: list = []
    caps = context_capabilities(BrokenCM(), traced)
    processor = caps[0].processor
    history = [FakeMsg(FakePart("keep me"))]
    assert processor(list(history)) == history  # degradation, never a crash


def test_capabilities_gated_by_flags():
    """The guard and caching are independent gates (#338): `per_request`
    controls compaction, `models.prompt_cache` controls caching.

    R93-B adds two capabilities that are not gated by either flag (tool-output
    bounding and cache-bust reporting), so the assertions name the gated ones
    rather than pinning the whole list."""
    from types import SimpleNamespace

    cm = ContextManager(model_limit=6_000)
    traced: list = []
    off = SimpleNamespace(prompt_cache=False, prompt_cache_messages=True,
                          prompt_cache_settings={})
    on = SimpleNamespace(prompt_cache=True, prompt_cache_messages=True,
                         prompt_cache_settings={})

    def gated(caps):
        return [type(c).__name__ for c in caps
                if type(c).__name__ in ('ProcessHistory', 'Caching')]

    assert gated(context_capabilities(
        cm, traced, per_request=False, models=off)) == []
    caps = context_capabilities(cm, traced, per_request=True, models=off)
    assert gated(caps) == ['ProcessHistory'] and isinstance(caps[0], ProcessHistory)
    caps = context_capabilities(cm, traced, per_request=False, models=on)
    assert gated(caps) == ['Caching']
    assert gated(context_capabilities(
        cm, traced, per_request=False, models=None)) == []


def test_caching_capability_emits_unified_cache_setting():
    assert Caching().get_model_settings() == {"cache": True}


def test_prompt_assembler_forwards_capabilities_to_agent():
    assembler = PromptAssembler()
    caps = [Caching()]
    agent = assembler.agent(TestModel(), "instructions", [], capabilities=caps)
    assert agent._cap_model_settings == {"cache": True}


@pytest.mark.asyncio
async def test_agent_run_compacts_history_before_first_request():
    """End-to-end at the model seam: a persisted history over the limit is
    mechanically compacted before the FIRST model request goes out."""
    cm = ContextManager(model_limit=6_000)
    traced: list = []
    seen: list[list[ModelMessage]] = []

    def fn(messages, info):
        seen.append(list(messages))
        return ModelResponse(parts=[TextPart(content="done")])

    agent = Agent(
        model=FunctionModel(fn),
        capabilities=context_capabilities(cm, _collector(traced)),
    )
    history = [_pyai_user("start the task")]
    for i in range(5):
        history.extend(_pyai_tool_return("r" * 4000, f"call_{i}"))
    history.extend(_pyai_user(f"turn {i}") for i in range(10))
    await agent.run("finish up", message_history=history)
    assert seen, "model never called"
    first_request = seen[0]
    stubbed = [
        p.content for m in first_request for p in m.parts
        if isinstance(p, ToolReturnPart) and CLEARED_STUB in str(p.content)
    ]
    # Budget walk (keep 50% of 6000 = 3000 tokens): the newest returns fill
    # the budget, the oldest 3 are stubbed before the request goes out.
    assert len(stubbed) == 3, "old tool returns reached the wire unstubbed"
    assert len(_events(traced)) >= 1


def _pyai_tool_return(content: str, tool_call_id: str):
    """Real-shape history pair: the call lives in a ModelResponse (the
    assistant asked), the return in the following ModelRequest."""
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        ToolCallPart,
        ToolReturnPart,
    )

    call = ToolCallPart(tool_name="read_file", args={"path": "x"},
                        tool_call_id=tool_call_id)
    ret = ToolReturnPart(tool_name="read_file", content=content,
                         tool_call_id=tool_call_id)
    return [ModelResponse(parts=[call]), ModelRequest(parts=[ret])]


def _pyai_user(text: str):
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    return ModelRequest(parts=[UserPromptPart(content=text)])


# R109 #474: the completion budget has to fit what the window has left.
# Measured failure (2026-12-21T04:41:12Z, session 2bec7ce1): history 122,248
# plus overhead 17,840 against a 128,000 window, `max_tokens` a flat 65,536.
# The model spent the room thinking, stopped on `length` with nothing to say,
# and the run died naming a number the operator never set.

from dataclasses import dataclass  # noqa: E402


@dataclass
class FakeRequestContext:  # noqa: D101 - minimal stand-in for the wire seam
    model_settings: dict | None
    messages: list


def _bound_cap(cm, traced=None, **kwargs):
    from codingdude.run_pipeline import BoundMaxTokens

    return BoundMaxTokens(cm, traced, **kwargs)


@pytest.mark.asyncio
async def test_bound_max_tokens_clamps_to_the_room_left():
    cm = ContextManager(model_limit=128_000, reserved=17_840)
    history = [FakeMsg(FakePart("x" * 400_000))]  # 100,000 tokens
    rctx = FakeRequestContext({"max_tokens": 65_536}, history)
    out = await _bound_cap(cm).prepare_model_request(None, rctx)
    assert out.model_settings["max_tokens"] == 128_000 - 17_840 - 100_000


@pytest.mark.asyncio
async def test_bound_max_tokens_leaves_a_roomy_request_alone():
    cm = ContextManager(model_limit=128_000, reserved=17_840)
    history = [FakeMsg(FakePart("x" * 40_000))]  # 10,000 tokens
    rctx = FakeRequestContext({"max_tokens": 65_536}, history)
    out = await _bound_cap(cm).prepare_model_request(None, rctx)
    assert out is rctx


@pytest.mark.asyncio
async def test_bound_max_tokens_fails_open_on_a_guard_error():
    class BrokenCM:
        def total_tokens(self, messages):
            raise RuntimeError("estimator exploded")

    rctx = FakeRequestContext({"max_tokens": 65_536}, [])
    out = await _bound_cap(BrokenCM()).prepare_model_request(None, rctx)
    assert out is rctx


# R109 #477: the floor turned an over-window request into a 1024-token answer
# budget. Trace 2026-12-22T08:16:36Z: room -386, history 108,554 against a
# 128,000 window -> `Model token limit (1024) exceeded`.


@pytest.mark.asyncio
async def test_bound_max_tokens_refuses_a_request_that_cannot_be_answered():
    from codingdude.errors import ContextBudgetExhausted

    cm = ContextManager(model_limit=128_000, reserved=19_832,
                        windows=(("gemma-4-12b-it", 262_144),
                                 ("deepseek-flash", 128_000)))
    history = [FakeMsg(FakePart("x" * 500_000))]  # 125,000 tokens
    traced: list = []
    rctx = FakeRequestContext({"max_tokens": 65_536}, history)
    with pytest.raises(ContextBudgetExhausted) as excinfo:
        await _bound_cap(cm, traced.append).prepare_model_request(None, rctx)
    message = str(excinfo.value)
    assert "context budget exhausted" in message
    assert "108,168" in message  # the history budget, not just the window
    # The chain is named, so "refused at 128,000 on a 262,144 model" is a
    # fact the operator can act on rather than a number to hunt for.
    assert "deepseek-flash 128,000" in message
    assert "gemma-4-12b-it 262,144" in message
    over = [e for e in traced if e.get("type") == "CONTEXT_OVER_BUDGET"]
    assert len(over) == 1
    assert over[0]["room"] < 0


@pytest.mark.asyncio
async def test_bound_max_tokens_clamps_instead_of_refusing_when_compaction_is_off():
    # `models.compact_per_request = off` is the operator opting out of
    # trimming; the provider then arbitrates the over-window request, exactly
    # as before #477. Refusing there would break an explicit configuration.
    cm = ContextManager(model_limit=12_691, reserved=6_691)
    history = [FakeMsg(FakePart("x" * 49_268))]  # 12,317 tokens
    rctx = FakeRequestContext({"max_tokens": 65_536}, history)
    cap = _bound_cap(cm, refuse_over_budget=False)
    out = await cap.prepare_model_request(None, rctx)
    assert out.model_settings["max_tokens"] == 1024  # the floor, as before


def test_the_refusal_rides_the_compaction_flag():
    # The refusal is only safe where the ladder ran: same flag, one home.
    cm = ContextManager(model_limit=12_691, reserved=6_691)
    on = context_capabilities(cm, per_request=True)
    off = context_capabilities(cm, per_request=False)
    bound_on = [c for c in on if type(c).__name__ == "BoundMaxTokens"][0]
    bound_off = [c for c in off if type(c).__name__ == "BoundMaxTokens"][0]
    assert bound_on._refuse_over_budget is True
    assert bound_off._refuse_over_budget is False


@pytest.mark.asyncio
async def test_bound_max_tokens_never_asks_for_more_than_the_room_left():
    # 0 < room < floor: the request is still legal, so it goes out — clamped
    # to the real room, never inflated to the 1,024 floor (which on its own
    # put the request back over the window).
    cm = ContextManager(model_limit=12_691, reserved=6_691)  # budget 6,000
    history = [FakeMsg(FakePart("x" * 23_000))]  # 5,750 -> 250 room left
    rctx = FakeRequestContext({"max_tokens": 65_536}, history)
    # The guard-opt-out path: with compaction on, the same request is refused
    # (#488, below) — `room < floor` is the same doomed request as a negative
    # one, just quieter.
    out = await _bound_cap(
        cm, refuse_over_budget=False,
    ).prepare_model_request(None, rctx)
    assert out.model_settings["max_tokens"] == 250


# R109 #488: the floor is a REFUSAL threshold, not only a clamp. Measured
# 2026-12-23T06:31Z (run GzZVx45Bflc): `cleared: 0` at every rung while room
# walked 3,487 -> 39, then `Model token limit (39) exceeded`.


@pytest.mark.asyncio
async def test_bound_max_tokens_refuses_a_room_below_the_floor():
    from codingdude.errors import ContextBudgetExhausted

    cm = ContextManager(model_limit=12_691, reserved=6_691)  # budget 6,000
    history = [FakeMsg(FakePart("x" * 23_000))]  # 5,750 -> 250 room left
    traced: list = []
    rctx = FakeRequestContext({"max_tokens": 65_536}, history)
    with pytest.raises(ContextBudgetExhausted) as excinfo:
        await _bound_cap(cm, traced.append).prepare_model_request(None, rctx)
    message = str(excinfo.value)
    assert "250" in message          # the room that is left
    assert "1,024" in message        # the floor it must clear
    over = [e for e in traced if e.get("type") == "CONTEXT_OVER_BUDGET"]
    assert len(over) == 1
    assert over[0]["room"] == 250


@pytest.mark.asyncio
async def test_bound_max_tokens_refuses_the_measured_room_of_39():
    """The reported failure, with the trace's own numbers: history 110,336 +
    overhead 17,625 against a 128,000 window leaves 39 tokens, and the request
    went out as `max_tokens: 39`."""
    from codingdude.errors import ContextBudgetExhausted

    cm = ContextManager(model_limit=128_000, reserved=17_625)   # budget 110,375
    history = [FakeMsg(FakePart("x" * 441_344))]                # 110,336 tokens
    traced: list = []
    rctx = FakeRequestContext({"max_tokens": 65_536}, history)
    with pytest.raises(ContextBudgetExhausted) as excinfo:
        await _bound_cap(cm, traced.append).prepare_model_request(None, rctx)
    message = str(excinfo.value)
    assert "leaving 39 for the answer (the floor is 1,024)" in message
    assert "110,336" in message and "17,625" in message and "128,000" in message
    over = [e for e in traced if e.get("type") == "CONTEXT_OVER_BUDGET"]
    assert len(over) == 1 and over[0]["room"] == 39


@pytest.mark.asyncio
async def test_the_guard_reclaims_a_history_at_its_stub_floor():
    """R109 #488, the measured wall: a long session's floor is the sum of the
    parts nothing can shrink (prompts are never stubbed), so the ladder
    reported `cleared: 0` every request while room walked down to 39 tokens
    and the request went out capped at 39.

    Through the real seam: the guard drops oldest turn groups, the request that
    reaches the model leaves answer room, and the history handed in is
    untouched — the drop is request-scoped, nothing is persisted."""
    cm = ContextManager(model_limit=6_000, reserved=1_000)  # target 3,976
    traced: list = []
    seen: list[list[ModelMessage]] = []

    def fn(messages, info):
        seen.append(list(messages))
        return ModelResponse(parts=[TextPart(content="done")])

    agent = Agent(
        model=FunctionModel(fn),
        capabilities=context_capabilities(cm, _collector(traced)),
    )
    history = []
    for i in range(12):
        # ~1,000 tokens of prompt each: nothing in the ladder can shed it.
        history.append(_pyai_user(f"turn {i} " + "p" * 4_000))
    before = list(history)
    await agent.run("finish up", message_history=history)

    assert seen, "model never called"
    sent = seen[0]
    assert cm.total_tokens(sent) <= cm.history_target
    # The live turn survived and the oldest groups are the ones that went.
    assert any("finish up" in str(p.content)
               for m in sent for p in m.parts
               if getattr(p, "part_kind", "") == "user-prompt")
    assert len(sent) < len(history)
    assert history == before, "the drop leaked into the caller's history"
    events = _events(traced)
    assert events and events[-1]["dropped"] > 0
    assert events[-1]["history_target"] == cm.history_target


@pytest.mark.asyncio
async def test_a_wall_the_drop_rung_cannot_clear_is_refused_not_sent():
    """When the live turn alone fills the window there is nothing left to
    drop: refuse with the numbers rather than send `max_tokens: 39`."""
    from codingdude.errors import ContextBudgetExhausted

    cm = ContextManager(model_limit=2_000, reserved=500)
    traced: list = []

    def fn(messages, info):  # pragma: no cover - the guard must not get here
        raise AssertionError("a doomed request reached the model")

    agent = Agent(
        model=FunctionModel(fn),
        capabilities=context_capabilities(cm, _collector(traced)),
    )
    with pytest.raises(ContextBudgetExhausted) as excinfo:
        await agent.run("live turn " + "q" * 40_000, message_history=[])
    message = str(excinfo.value)
    assert f"the floor is {cm.completion_floor:,}" in message
    over = [e for e in traced if e.get("type") == "CONTEXT_OVER_BUDGET"]
    assert len(over) == 1 and over[0]["room"] < cm.completion_floor

