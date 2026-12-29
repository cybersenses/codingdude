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
"""Tests for the ContextManager (token estimation, limits, importance)."""
import json

import pytest

from codingdude.context import (
    ASSISTANT_STUB,
    CHARS_PER_TOKEN,
    CLEARED_STUB,
    COMPLETION_FLOOR_TOKENS,
    DEFAULT_PART_CHARS,
    MIN_COMPLETION_FLOOR_TOKENS,
    THINKING_ANSWER_FLOOR_TOKENS,
    THINKING_STUB,
    ContextManager,
    head_tail,
    mechanical_compact,
    model_limit_for,
    thinking_answer_floor,
)


class FakePart:
    def __init__(self, content: str, part_kind: str = "text",
                 signature: str | None = None):
        self.content = content
        self.part_kind = part_kind
        self.signature = signature


class FakeMessage:
    def __init__(self, *parts):
        self.parts = list(parts)


def test_estimate_tokens():
    cm = ContextManager()
    assert cm.estimate_tokens("hello world") == 2
    assert cm.estimate_tokens("") == 0
    assert cm.estimate_tokens("a" * 400) == 100


def test_usage_percent():
    cm = ContextManager(model_limit=1000)
    messages = [FakeMessage(FakePart("x" * 400))]
    stats = cm.usage(messages)
    assert 0 < stats.usage_percent <= 1
    assert stats.total_tokens == 100  # 400 chars / 4


def test_importance_scoring():
    cm = ContextManager()
    user_msg = FakeMessage(FakePart("deploy now", "user-prompt"))
    error_result = FakeMessage(FakePart("exit 1: test failed", "tool-return"))
    normal = FakeMessage(FakePart("some output", "text"))
    assert cm.importance(user_msg) >= 8
    assert cm.importance(error_result) >= 9
    assert cm.importance(normal) == 5


def test_needs_compaction():
    cm = ContextManager(model_limit=100, compact_at=0.80)
    small = [FakeMessage(FakePart("x" * 100))]
    large = [FakeMessage(FakePart("x" * 1000))]
    assert not cm.usage(small).needs_compaction
    assert cm.usage(large).needs_compaction


def test_model_limit_for():
    # Known provider names resolve from the table.
    assert model_limit_for("deepseek:deepseek-v4-pro") == 1_000_000
    assert model_limit_for("zai:glm-5.3") == 200_000
    # Unknown names fall back to the default.
    assert model_limit_for("openai:gpt-99") == 128_000
    # An explicit config override always wins.
    assert model_limit_for("zai:glm-5.3", override=64_000) == 64_000


def test_tool_call_args_count_toward_usage():
    # A real ToolCallPart has NO .content attribute — its JSON args ride in
    # .args (the deepseek-400 incident: 400k chars of args estimated as 0).
    class FakeToolCall:
        part_kind = "tool-call"

        def __init__(self, args):
            self.args = args

    cm = ContextManager()
    msg = FakeMessage(FakeToolCall('{"path": "' + "x" * 400 + '"}'))
    assert cm.message_tokens(msg) >= 100  # 400+ chars of args, not 0


def test_binary_content_counts_flat():
    # str(BinaryContent) stringifies megabytes of bytes (~2000x overcount);
    # images are billed a flat per-image token cost instead.
    class FakeBinary:
        data = b"\x89PNG" + b"\x00" * (3 * 1024 * 1024)
        part_kind = "user-prompt"

    cm = ContextManager()
    msg = FakeMessage(FakeBinary())
    assert 0 < cm.message_tokens(msg) <= 5000


def test_non_ascii_counts_heavier():
    # CJK text runs ~1 token per char, not 4 chars per token; 2 chars/token
    # is the documented approximation (under-triggering 2x is safer than 4x).
    cm = ContextManager()
    ascii_tokens = cm.message_tokens(FakeMessage(FakePart("a" * 400)))
    cjk_tokens = cm.message_tokens(FakeMessage(FakePart("好" * 400)))
    assert cjk_tokens >= ascii_tokens * 2


# --- mechanical_compact (R91 #337): per-request, LLM-free compaction ---


class FakeToolReturn:
    """Tool-return part shaped like pydantic-ai's (content + part_kind)."""

    def __init__(self, content: str, part_kind: str = "tool-return"):
        self.content = content
        self.part_kind = part_kind


def _over_limit_history(cm: ContextManager) -> list:
    """Old big tool returns (5), then the recent 10 messages. Crosses
    compact_at so mechanical_compact has work to do."""
    old = [FakeMessage(FakeToolReturn("r" * 4000)) for _ in range(5)]
    recent = [FakeMessage(FakePart(f"turn {i}")) for i in range(10)]
    return old + recent


def test_mechanical_compact_stubs_old_tool_returns():
    # Budget, not message count: 5 x 1000 tokens of returns vs a 3000-token
    # keep budget (50% of 6000) — everything past the budget is stubbed.
    cm = ContextManager(model_limit=6_000)
    history = _over_limit_history(cm)
    assert cm.usage(history).needs_compaction  # 5010/6000 > 0.80
    compacted, cleared = mechanical_compact(history, cm)
    # Worked example of the budget walk (keep budget = 6000 x 0.5 = 3000):
    # newest-first, the 10 recent turns cost ~10 tokens; each big return
    # costs 1000; adding the third return reaches 3010 > 3000, so the walk
    # stops there and idx 0..2 (returns 1-3, the oldest) are stubbed.
    assert cleared == 3
    assert compacted[:3] != history[:3]  # stubbed
    assert compacted[3:5] == history[3:5]  # newest two returns kept
    assert compacted[5:] == history[5:]
    # ...no parts dropped (tool-call/result pairing survives validation).
    assert [len(m.parts) for m in compacted] == [len(m.parts) for m in history]
    # The result is actually under the trigger.
    assert not cm.usage(compacted).needs_compaction


def test_mechanical_compact_stubs_big_returns_inside_the_window():
    # pydantic-ai merges consecutive user turns in-run, so message-count
    # windows lie: big returns can sit inside the newest 10 MESSAGES. The
    # budget walk still reclaims the oldest of them (2 of 5 here) — size,
    # not recency-by-count, decides what gets stubbed.
    cm = ContextManager(model_limit=6_000)
    history = [FakeMessage(FakePart("start"))]
    history += [FakeMessage(FakeToolReturn("r" * 4000)) for _ in range(5)]
    history += [FakeMessage(FakePart("a")) for _ in range(3)]
    assert cm.usage(history).needs_compaction
    compacted, cleared = mechanical_compact(history, cm)
    # Budget walk: newest 3 tiny messages, then 3 big returns fill the
    # 3000-token budget; returns 4 and 5 are stubbed (still inside any
    # message-count window — the window would have kept all five).
    # #463: two oldest big returns stubbed (indices 1-2 of the walk) AND the
    # stale assistant text at index 0 reclaimed — prose older than the budget
    # window is now reclaimed too, which is why the count is 3, not 2.
    assert [m.parts[0].content for m in compacted[1:3]] == [CLEARED_STUB] * 2
    assert compacted[0].parts[0].content == ASSISTANT_STUB
    assert compacted[3:] == history[3:]
    assert cleared == 3


def test_mechanical_compact_noop_under_threshold():
    cm = ContextManager(model_limit=100_000)
    history = [FakeMessage(FakeToolReturn("small"))]
    compacted, cleared = mechanical_compact(history, cm)
    assert cleared == 0
    assert compacted == history


def test_mechanical_compact_keeps_user_prompts_verbatim():
    # User intent is never stubbed, wherever it sits in the budget walk.
    cm = ContextManager(model_limit=6_000)
    history = [FakeMessage(FakePart("user intent", "user-prompt"))]
    history += [FakeMessage(FakeToolReturn("r" * 4000)) for _ in range(5)]
    history += [FakeMessage(FakePart("a")) for _ in range(3)]
    assert cm.usage(history).needs_compaction
    compacted, cleared = mechanical_compact(history, cm)
    for msg in compacted:
        if msg.parts[0].part_kind == "user-prompt":
            assert msg.parts[0].content == "user intent"


def test_mechanical_compact_truncates_oversized_recent_return():
    cm = ContextManager(model_limit=10_000)
    big = FakeToolReturn("x" * 50_000)
    history = [FakeMessage(big), FakeMessage(FakePart("now"))]
    compacted, cleared = mechanical_compact(history, cm,
                                            max_part_chars=DEFAULT_PART_CHARS)
    assert cleared == 1  # the oversized recent return had to be reclaimed
    assert len(compacted[0].parts[0].content) <= DEFAULT_PART_CHARS + 100
    assert compacted[1] == history[1]


def test_mechanical_compact_does_not_mutate_input():
    cm = ContextManager(model_limit=6_000)
    history = _over_limit_history(cm)
    snapshot = [list(m.parts) for m in history]
    mechanical_compact(history, cm)
    assert [list(m.parts) for m in history] == snapshot


def test_mechanical_compact_keeps_the_tail_of_an_oversized_return():
    """#463: the verdict lives at the END of a pytest / mypy / ruff log.

    The old head-only slice kept the first N chars and dropped exactly the
    line that proves the claim. Head+tail — the policy the harness band
    already uses — keeps both ends and drops the middle.
    """
    cm = ContextManager(model_limit=10_000)
    body = "x" * 40_000
    history = [
        FakeMessage(FakeToolReturn(body + "7 passed in 1.2s")),
        FakeMessage(FakePart("now")),
    ]
    compacted, _ = mechanical_compact(history, cm, max_part_chars=DEFAULT_PART_CHARS)
    kept = compacted[0].parts[0].content
    assert "7 passed in 1.2s" in kept   # the verdict survives
    assert "x" * 100 in kept            # and so does the head
    assert len(kept) <= DEFAULT_PART_CHARS + 100  # cap + markers


def test_the_oversized_part_cap_follows_the_budget():
    """#466: a fixed 8,000-char cap is a lie about the budget.

    Measured on the real retry: one huge tool return on a ~82k-token keep
    budget became a 2,045-token history — 97% of the room the trim was
    allowed to keep, discarded because the cap was a constant. The cap now
    grows with what is left after the other messages, and a part that already
    fits is not touched at all.
    """
    body = "x" * 400_000 + "7 passed"
    history = [FakeMessage(FakePart("go")), FakeMessage(FakeToolReturn(body))]

    tight, _ = mechanical_compact(
        history, ContextManager(model_limit=2_000), force=True)
    roomy, _ = mechanical_compact(
        history, ContextManager(model_limit=400_000), force=True)

    kept_tight = tight[-1].parts[0].content
    kept_roomy = roomy[-1].parts[0].content
    # A budget of ~1k tokens keeps the floor: today's behaviour, unchanged.
    assert len(kept_tight) <= DEFAULT_PART_CHARS + 100
    # A budget that has room keeps the return, not a stub of it.
    assert len(kept_roomy) > len(kept_tight) * 5
    assert kept_roomy.endswith("7 passed")


def test_the_part_cap_splits_the_budget_between_several_returns():
    """n > 1 is the branch a one-return history never reaches.

    The split is the whole contract: "whatever is left after the other
    messages, divided between the oversized parts" is untested arithmetic in
    the single-part case, because there `others` is ~0 and the divisor is 1.
    """
    cm = ContextManager(model_limit=40_000)          # keep budget = 20k tokens
    history = [
        FakeMessage(FakeToolReturn("x" * 100_000 + f"tail{i}")) for i in range(3)
    ]

    compacted, cleared = mechanical_compact(history, cm, force=True)

    assert cleared == 3
    cap = cm.available * 0.5 * CHARS_PER_TOKEN / 3   # the documented split
    for i, msg in enumerate(compacted):
        text = msg.parts[0].content
        assert len(text) <= cap + 60, (len(text), cap)   # + the markers
        assert f"tail{i}" in text[-200:], "each return keeps its own tail"
    total = sum(cm.estimate_tokens(m.parts[0].content) for m in compacted)
    assert total <= cm.available * 0.5 * 1.02, (
        f'the three parts together must fit the keep budget, got {total}'
    )


def test_head_tail_stays_bounded_at_the_ratio_extremes():
    """#463 review: a ratio that computes to a zero tail must not disable it.

    `text[-0:]` is the WHOLE string, so an unclamped `limit - head` returned
    the input plus the marker - truncation silently off, which is the one
    thing the helper exists to prevent.
    """
    text = "x" * 5_000
    for ratio in (0.0, 0.5, 1.0):
        kept = head_tail(text, 1_000, tail_ratio=ratio)
        assert len(kept) <= 1_100            # limit + marker
        assert 'middle dropped' in kept      # it really did drop the middle
        assert kept.endswith("x")            # the tail (the verdict) survives


def test_mechanical_compact_reclaims_old_assistant_text():
    """#463: assistant prose was a reclamation blind spot.

    Only tool returns were ever stubbed, so a history whose bulk was model
    narration overflowed with the guard silent. Old prose becomes a stub; the
    newest message keeps its text verbatim.
    """
    cm = ContextManager(model_limit=6_000)
    history = [FakeMessage(FakePart("plan " * 4000)) for _ in range(4)]
    history += [FakeMessage(FakePart("live turn", "user-prompt"))]
    assert cm.usage(history).needs_compaction
    compacted, cleared = mechanical_compact(history, cm)
    assert cleared == len(history) - 1
    assert compacted[0].parts[0].content == ASSISTANT_STUB
    assert compacted[-1].parts[0].content == "live turn"


def test_mechanical_compact_reclaims_old_thinking():
    """#474: thinking was counted in the budget but never reclaimed.

    Measured on a live session: 56,992 of a 103,767-token history was
    thinking and 49,170 of it sat older than the keep window, while the guard
    cleared 59 parts and reclaimed ~3 tokens a request.
    """
    cm = ContextManager(model_limit=6_000)
    history = [FakeMessage(FakePart("thinking " * 3000, "thinking"))
               for _ in range(4)]
    history += [FakeMessage(FakePart("live turn", "user-prompt"))]
    assert cm.usage(history).needs_compaction
    compacted, cleared = mechanical_compact(history, cm)
    assert cleared == len(history) - 1
    assert compacted[0].parts[0].content == THINKING_STUB
    assert compacted[-1].parts[0].content == "live turn"


def test_mechanical_compact_leaves_signed_thinking_alone():
    """A signature is validated against the text, so stubbing breaks replay."""
    cm = ContextManager(model_limit=6_000)
    signed = FakePart("thought " * 3000, "thinking", signature="sig-1")
    history = [FakeMessage(signed) for _ in range(4)]
    history += [FakeMessage(FakePart("live turn", "user-prompt"))]
    compacted, _ = mechanical_compact(history, cm)
    assert compacted[0].parts[0].content == signed.content


# R106 #460: instructions ride every request but no message accounts for
# them, so a budget measured against the whole window is a lie. The
# measured failure: 40,527-token request, 24,576 window, ~11.6k of it
# instructions, guard silent.


def test_reserve_shrinks_the_history_budget_not_the_window():
    cm = ContextManager(model_limit=1_000, compact_at=0.80, reserved=600)
    assert cm.model_limit == 1_000  # the reported window never shrinks
    assert cm.available == 400  # history gets what is left over


def test_reserve_makes_compaction_fire_earlier():
    messages = [FakeMessage(FakePart("x" * 1_600))]  # 400 tokens
    unreserved = ContextManager(model_limit=1_000, compact_at=0.80)
    reserved = ContextManager(model_limit=1_000, compact_at=0.80, reserved=600)
    assert not unreserved.usage(messages).needs_compaction  # 400 < 800
    assert reserved.usage(messages).needs_compaction  # 400 >= 320


def test_usage_percent_counts_reserved_overhead():
    cm = ContextManager(model_limit=1_000, reserved=500)
    stats = cm.usage([FakeMessage(FakePart("x" * 1_000))])  # 250 tokens
    assert stats.total_tokens == 250
    assert stats.reserved_tokens == 500
    # Half the window is overhead before any history is counted.
    assert stats.usage_percent == pytest.approx(0.75)


def test_reserve_returns_the_budget_and_never_collapses_it():
    cm = ContextManager(model_limit=1_000)
    assert cm.reserve(400) == 600
    assert cm.available == 600
    # A reserve that eats the whole window collapses the budget to 1 token:
    # maximally aggressive compaction, never 0 (which would disable the
    # guard) and never more than the window.
    assert cm.reserve(5_000) == 1


def test_fixed_cost_filling_the_window_cannot_fit_any_history():
    """R106 #462: the measured run carried 41,695 of fixed cost (9,921
    instructions + ~31.8k tool schemas) against a 40,960 window -- the
    request itself was already illegal, no history size could save it."""
    cm = ContextManager(model_limit=40_960, compact_at=0.80)
    cm.reserve(41_695)
    assert cm.cannot_fit_any_history is True


def test_fixed_cost_at_the_window_cannot_fit_any_history():
    cm = ContextManager(model_limit=40_960, compact_at=0.80)
    cm.reserve(40_960)
    assert cm.cannot_fit_any_history is True


def test_fixed_cost_past_the_trigger_still_fits_a_small_conversation():
    # Measured on this repo: 4,781 instructions + 28,238 tool schemas =
    # 33,019 on a 40,960 window. Over compact_at (32,768), yet the request
    # is legal -- so the refusal must NOT fire here.
    cm = ContextManager(model_limit=40_960, compact_at=0.80)
    cm.reserve(33_019)
    assert cm.cannot_fit_any_history is False


def test_fixed_cost_under_the_trigger_still_leaves_room():
    cm = ContextManager(model_limit=40_960, compact_at=0.80)
    cm.reserve(9_921)  # instructions alone: the pre-#462 reserve
    assert cm.cannot_fit_any_history is False


def test_unreserved_manager_can_fit():
    assert ContextManager(model_limit=1_000).cannot_fit_any_history is False


def test_mechanical_compact_keep_window_shrinks_with_the_reserve():
    # 8 x 1,000-token tool returns.
    history = [FakeMessage(FakeToolReturn("x" * 4_000)) for _ in range(8)]
    unreserved = ContextManager(model_limit=10_000, compact_at=0.80)
    reserved = ContextManager(model_limit=10_000, compact_at=0.80, reserved=6_000)
    _, cleared_unreserved = mechanical_compact(history, unreserved)
    _, cleared_reserved = mechanical_compact(history, reserved)
    # keep_budget is half the *budget*: 5,000 unreserved, 2,000 reserved.
    assert (cleared_unreserved, cleared_reserved) == (3, 6)


# --- R109 #477: the valve's last rungs -----------------------------------
# Measured (session 2bec7ce1, run DvHGOGTdiZo, trace 08:15:43Z-08:16:36Z):
#   CONTEXT_COMPACTED cleared=384 before_tokens=107354 after_tokens=107356
#   CONTEXT_MAX_TOKENS requested=65536 allowed=1024 room=-386 history=108554
# The pass fired every request, reclaimed ~2 tokens, and the request went out
# over the window with a 1024-token answer budget.


def _prompts(history):
    return [
        p.content for m in history for p in m.parts
        if p.part_kind == "user-prompt"
    ]


def test_a_second_pass_reports_no_work():
    """The trace's `cleared: 384` on a 2-token change was a no-op counted as
    work: `_replaced_part` was applied unconditionally, so an already-stubbed
    part counted as changed every single request."""
    cm = ContextManager(model_limit=6_000)
    history = [FakeMessage(FakePart("narrated " + "y" * 4_000)) for _ in range(6)]
    history.append(FakeMessage(FakePart("now")))
    first, cleared_first = mechanical_compact(history, cm)
    assert cleared_first > 0
    second, cleared_second = mechanical_compact(first, cm, force=True)
    assert cleared_second == 0
    assert cm.total_tokens(second) == cm.total_tokens(first)


def test_an_oversized_old_user_prompt_is_truncated_not_stubbed():
    # 86% of the measured session's history was user prompts, and after #474
    # reclaimed thinking they were the only pool left -- with no branch for
    # them the ladder had nothing to do while the history kept growing.
    cm = ContextManager(model_limit=6_000)
    prompt = "START " + "p" * 20_000 + " END-OF-THE-BRIEF"
    history = [FakeMessage(FakePart(prompt, "user-prompt"))]
    history += [FakeMessage(FakePart("recent")) for _ in range(3)]
    assert cm.usage(history).needs_compaction
    compacted, cleared = mechanical_compact(history, cm)
    kept = _prompts(compacted)[0]
    assert cleared == 1
    assert len(kept) <= DEFAULT_PART_CHARS + 100
    assert kept.startswith("START") and "END-OF-THE-BRIEF" in kept
    assert "[middle dropped]" in kept


def test_the_live_turn_prompt_is_never_truncated():
    # The newest message carries the turn being served: its prompt is not a
    # candidate, however oversized (that is a refusal, not a trim). Even at a
    # keep window it alone exhausts, it stays verbatim.
    cm = ContextManager(model_limit=8_000)
    recent = [FakeMessage(FakePart("turn " + "t" * 4_000)) for _ in range(3)]
    live = "NOW: " + "q" * 40_000
    history = [FakeMessage(FakePart("ancient " + "a" * 40_000, "user-prompt"))]
    history += recent
    history.append(FakeMessage(FakePart(live, "user-prompt")))
    compacted, cleared = mechanical_compact(history, cm)
    assert cleared  # the old prompt was trimmed
    assert _prompts(compacted)[-1] == live
    assert len(_prompts(compacted)[0]) < 40_000


def test_the_keep_window_escalates_until_the_history_fits():
    """A protected tail that alone exceeds the budget is the other way the
    ladder stalled: the oldest messages are already stubs, so nothing can be
    cleared without reaching further into the window."""
    history = []
    for i in range(10):
        history.append(FakeMessage(FakePart(f"turn {i}", "user-prompt")))
        history.append(FakeMessage(FakePart(f"narration {i} " + "y" * 4_000)))
    # Budget 6,000: half the keep window is 3,000, so the newest narration
    # alone fills it and the walk protects the tail verbatim.
    cm = ContextManager(model_limit=6_000)
    assert cm.usage(history).needs_compaction
    compacted, cleared = mechanical_compact(history, cm)
    assert cleared > 0
    assert cm.total_tokens(compacted) <= cm.available


def test_a_truncated_part_is_not_truncated_again():
    # The guard runs on every request: re-truncating an already-truncated part
    # would erode it a little more each turn and report work that is not done.
    cm = ContextManager(model_limit=6_000)
    history = [FakeMessage(FakeToolReturn("z" * 40_000))]
    history += [FakeMessage(FakePart("recent"))]
    once, _ = mechanical_compact(history, cm, max_part_chars=DEFAULT_PART_CHARS)
    kept_once = once[0].parts[0].content
    twice, cleared_twice = mechanical_compact(
        once, cm, max_part_chars=DEFAULT_PART_CHARS, force=True,
    )
    assert cleared_twice == 0
    assert twice[0].parts[0].content == kept_once


# R109 #488 — the wall. Trace 2026-12-23T06:27-06:31Z (run GzZVx45Bflc):
#   CONTEXT_COMPACTED cleared=0 before=110336 after=110336 budget=110375
#   CONTEXT_MAX_TOKENS allowed=39 room=39 history_tokens=110336
#   RUN_ERROR "Model token limit (39) exceeded before any response was
#              generated."
# Room walked 3487 -> 39 over four minutes while the ladder reported no work
# at every rung: stubbing is not removing, so a long session's floor is the
# sum of its smallest parts and the guard had nothing left to shed.


def _turn_prompts(pairs: int, chars: int = 1_000) -> list:
    """`pairs` user turns whose prompts alone are ~`chars/4` tokens each.

    A prompt is never stubbed and never truncated below `DEFAULT_PART_CHARS`,
    so these are the parts that set a long session's floor: stubbing the
    narration around them cannot go below it.
    """
    return [
        FakeMessage(FakePart(f"turn {i} " + "p" * chars, "user-prompt"))
        for i in range(pairs)
    ]


def test_the_compaction_target_leaves_room_for_the_answer():
    # The ladder used to stop at the whole budget, so the guard was allowed to
    # leave the history at 100% of it with nothing left to answer with.
    cm = ContextManager(model_limit=128_000, reserved=17_625)
    assert cm.available == 110_375
    assert cm.completion_floor == COMPLETION_FLOOR_TOKENS
    assert cm.history_target == 110_375 - COMPLETION_FLOOR_TOKENS
    assert cm.available - cm.history_target == COMPLETION_FLOOR_TOKENS


def test_the_completion_floor_never_asks_for_more_than_the_window_can_give():
    # A 8,142-token window with 6,942 of per-request overhead leaves 1,200
    # tokens of history room in total: a flat 1,024-token answer floor would
    # allow a 176-token conversation and refuse everything else, which
    # test_lifecycle's configured-window case is exactly. Half the budget
    # protects the answer without making the run impossible.
    cm = ContextManager(model_limit=8_142, reserved=6_942)
    assert cm.available == 1_200
    assert cm.completion_floor == 600
    assert cm.history_target == 600
    # Never below a usable answer, however small the window.
    assert ContextManager(model_limit=100).completion_floor == (
        MIN_COMPLETION_FLOOR_TOKENS)
    # A window that can afford the full floor still gets it.
    cm = ContextManager(model_limit=128_000, reserved=17_625)
    assert cm.completion_floor == COMPLETION_FLOOR_TOKENS


def test_the_drop_rung_is_opt_in():
    # Persisting callers (run-start `maybe_compact`, the post-overflow retry)
    # must never lose a message: only the request-scoped guard may drop.
    cm = ContextManager(model_limit=2_000)          # target 976
    history = _turn_prompts(6)                      # floor ~1,500 tokens
    assert cm.total_tokens(history) > cm.history_target
    kept, _ = mechanical_compact(history, cm, force=True)
    assert len(kept) == len(history)
    dropped, _ = mechanical_compact(history, cm, force=True, drop_oldest=True)
    assert len(dropped) < len(history)


def test_the_drop_rung_drops_whole_turn_groups_and_keeps_the_live_turn():
    cm = ContextManager(model_limit=2_000)
    history = _turn_prompts(6)
    live = history[-1].parts[0].content            # the turn being served
    dropped, _ = mechanical_compact(history, cm, force=True, drop_oldest=True)
    assert cm.total_tokens(dropped) <= cm.history_target
    prompts = _prompts(dropped)
    assert live in prompts                         # the live turn survived
    assert prompts == [f"turn {i} " + "p" * 1_000 for i in range(3, 6)]
    assert dropped[-1] is history[-1]


def test_the_drop_rung_leaves_a_promptless_history_alone():
    # Nothing to group by means nothing safe to drop: leave it and let the
    # guard refuse, rather than guess at a boundary.
    cm = ContextManager(model_limit=2_000)
    history = [FakeMessage(FakePart("a " + "z" * 4_000)) for _ in range(6)]
    out, _ = mechanical_compact(history, cm, force=True, drop_oldest=True)
    assert len(out) == len(history)


def test_the_drop_rung_keeps_a_tool_call_and_its_return_together():
    # A turn group holds the prompt, the call and the return, so dropping at a
    # group boundary can never orphan a `ToolReturnPart`.
    cm = ContextManager(model_limit=3_000)
    history = []
    for i in range(4):
        history.append(FakeMessage(
            FakePart(f"turn {i} " + "p" * 2_000, "user-prompt")))
        history.append(FakeMessage(FakePart(f"call {i}", "tool-call")))
        history.append(FakeMessage(FakeToolReturn(f"result {i} " + "r" * 4_000)))
    dropped, _ = mechanical_compact(history, cm, force=True, drop_oldest=True)
    assert len(dropped) < len(history)
    kinds = [m.parts[0].part_kind for m in dropped]
    assert kinds == ["user-prompt", "tool-call", "tool-return"] * (
        len(dropped) // 3)


def test_a_thinking_model_reserves_its_own_completion_allowance():
    """R111: the flat 1,024-token floor is measured against a model that
    writes text immediately.

    gemma at `reasoning_effort=high` spent 25,100 tokens of thinking and
    answered nothing, so a 1,024-token floor left the guard no lever: the
    history was allowed to fill the window and the model had nowhere to think.
    The floor for such a model is the completion allowance its endpoint
    advertises.
    """
    cm = ContextManager(
        model_limit=128_000, reserved=17_625, answer_floor=32_768,
    )
    assert cm.available == 110_375
    assert cm.completion_floor == 32_768
    assert cm.history_target == 110_375 - 32_768
    # The flat constant is what a non-thinking model gets.
    assert ContextManager(
        model_limit=128_000, reserved=17_625,
    ).completion_floor == COMPLETION_FLOOR_TOKENS


def test_a_thinking_floor_is_still_capped_by_half_the_budget():
    """A floor the window cannot meet refuses every request (that rule is not
    weakened for thinking models): the room a request is asked to leave must be
    one it could have had."""
    cm = ContextManager(
        model_limit=40_000, reserved=10_000, answer_floor=32_768,
    )
    assert cm.available == 30_000
    assert cm.completion_floor == 15_000
    assert cm.history_target == 15_000
    # Never below a usable answer, however small the window.
    assert ContextManager(
        model_limit=100, answer_floor=32_768,
    ).completion_floor == MIN_COMPLETION_FLOOR_TOKENS


def test_a_thinking_floor_survives_a_model_with_no_measured_cap():
    """The floor cannot depend on the probe having succeeded: an endpoint
    may be silent, or have no key to be asked with."""
    assert thinking_answer_floor("deepseek:deepseek-flash") == (
        THINKING_ANSWER_FLOOR_TOKENS)


def test_the_thinking_floor_is_the_smallest_of_the_failover_chain():
    """Any member of the chain may answer, so the room must suit the least
    generous one — the same rule the window follows (#467).

    Measured through the boot probe, not by poking the cache: the two caps
    arrive from the two endpoints' own `/models` answers.
    """
    from codingdude.config import ModelLineup, ProviderDef
    from codingdude.context import prime_context_lengths, reset_probe_cache

    lineup = ModelLineup(
        main='local:big', subagent='local:big', fallback='cloud:small',
    )
    providers = {
        'local': ProviderDef(base_url='http://127.0.0.1:1/v1'),
        'cloud': ProviderDef(base_url='http://127.0.0.1:2/v1'),
    }
    caps = {
        'http://127.0.0.1:1/v1/models': 32_768,
        'http://127.0.0.1:2/v1/models': 4_096,
    }

    def send(url, headers, body):
        cap = caps.get(url)
        if cap is None:
            return 404, ''
        return 200, json.dumps({'data': [{
            'id': url.split('/')[-2], 'context_length': 128_000,
            'top_provider': {'max_completion_tokens': cap},
        }]})

    reset_probe_cache()
    try:
        prime_context_lengths(lineup, providers, transport=send)
        assert thinking_answer_floor('local:big', 'cloud:small') == 4_096
        # Matched on the bare form the run resolves, like every window lookup.
        assert thinking_answer_floor('big') == 32_768
    finally:
        reset_probe_cache()



def test_a_history_over_the_message_limit_is_folded_with_its_text_kept():
    """R112 follow-up: gemma's chat template loops per message (O(n^2)).

    Probe against magnitude's gemma-4-12B-it-qat (2026-12-25): 400 messages
    answered 200, 600 answered 400 "template execution exceeded step limit".
    The live session had 751 messages and every gemma call failed that way
    while the token budget was comfortable, so the count is its own axis.
    """
    cm = ContextManager(model_limit=200_000, reserved=1_000, max_messages=50)
    messages = []
    for i in range(120):
        messages.append(FakeMessage(FakePart(f"prompt {i}", "user-prompt")))
        messages.append(FakeMessage(FakePart(f"answer {i}", "text")))
    assert cm.usage(messages).needs_compaction
    out, cleared = mechanical_compact(messages, cm)
    assert len(out) <= 50
    assert cleared > 0
    assert out[-1] is messages[-1]  # the live turn is never folded
    digest = out[0].parts[0].content
    assert digest.startswith("[Earlier turns folded")
    assert "prompt 0" in digest  # the oldest text is kept, not dropped


def test_a_history_within_the_message_limit_is_left_alone():
    cm = ContextManager(model_limit=200_000, max_messages=50)
    messages = [
        FakeMessage(FakePart(f"prompt {i}", "user-prompt")) for i in range(10)
    ]
    assert not cm.usage(messages).needs_compaction
    out, cleared = mechanical_compact(messages, cm)
    assert cleared == 0
    assert out == messages


def test_trimming_starts_before_the_guard_would_refuse_the_run():
    """A long turn on a 131k model with a 32k answer was refused at 97k tokens:
    trimming waited for 80% of the budget, and the answer room ended it at 73%."""
    from codingdude.context import mechanical_compact

    cm = ContextManager(model_limit=131_072, answer_floor=32_768)
    cm.reserve(10_324)
    history = [FakeMessage(FakePart('fix it', 'user-prompt'))] + [
        FakeMessage(FakePart('x' * 8_000, 'tool-return')) for _ in range(45)]

    total = cm.total_tokens(history)
    assert cm.room_after(total) < cm.completion_floor
    assert total < cm.available * cm.compact_at
    assert cm.usage(history).needs_compaction
    trimmed, cleared = mechanical_compact(history, cm)
    assert cleared
    assert cm.room_after(cm.total_tokens(trimmed)) >= cm.completion_floor
