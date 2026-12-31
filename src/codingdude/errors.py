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
"""CodingDude exception taxonomy. Everything user-visible derives from the base."""

from __future__ import annotations

import re
from dataclasses import dataclass


class CodingDudeError(Exception):
    """Base for all CodingDude-specific errors."""


class BudgetExceeded(CodingDudeError):
    """A Session crossed its Budget Cap; the run is hard-stopped."""

    def __init__(self, spent_usd: float, cap_usd: float):
        self.spent_usd = spent_usd
        self.cap_usd = cap_usd
        super().__init__(
            f'Budget cap exceeded: ${spent_usd:.2f} spent (cap ${cap_usd:.2f})'
        )


class ConfigError(CodingDudeError):
    """Configuration is invalid or contradictory."""


class GateRequired(CodingDudeError):
    """An action needs Approval; the run pauses/aborts per ADR-0003."""

    def __init__(self, command: str):
        self.command = command
        super().__init__(f'gate required for: {command}')


class ContextWindowExceeded(CodingDudeError):
    """The fixed per-request cost fills the model's context window.

    R106 #462: instructions plus tool schemas alone reach `model_limit`, so an
    empty conversation is already `exceed_context_size_error`. Raised in
    assembly, before a request the provider would reject.
    """

    def __init__(
        self,
        *,
        instructions_tokens: int,
        tool_tokens: int,
        tool_count: int,
        model_limit: int,
        model_name: str,
    ):
        self.instructions_tokens = instructions_tokens
        self.tool_tokens = tool_tokens
        self.tool_count = tool_count
        self.model_limit = model_limit
        self.model_name = model_name
        overhead = instructions_tokens + tool_tokens
        super().__init__(
            f'the request itself does not fit {model_name}: instructions '
            f'{instructions_tokens:,} + {tool_count} tool schemas '
            f'{tool_tokens:,} = {overhead:,} tokens against a '
            f'{model_limit:,}-token window, leaving nothing for the '
            f'conversation. No history can make this fit — raise the model\'s '
            f'context window, or reduce the toolset (see ticket #464).'
        )


class ContextBudgetExhausted(CodingDudeError):
    """History plus fixed overhead fills the window; no answer room is left.

    R109 #477. The per-request guard compacts mechanically before every
    request, so reaching this means the reclaimable pool is gone — the turn's
    own prompt, or a single message inside the keep window — and the request
    provably cannot be answered. Sending it anyway is what produced the
    reported failure: `max_tokens` clamped to the 1024 floor, the model spent
    it thinking, stopped on `length`, and pydantic-ai raised
    `OutputTokenLimitExceeded` naming 1024 — a number the operator never set
    and cannot find in their config.
    """

    def __init__(
        self,
        *,
        history_tokens: int,
        reserved_tokens: int,
        model_limit: int,
        room: int,
        floor: int,
        windows: tuple[tuple[str, int], ...] = (),
    ):
        self.history_tokens = history_tokens
        self.reserved_tokens = reserved_tokens
        self.model_limit = model_limit
        self.room = room
        self.floor = floor
        self.windows = windows
        budgeted_on = _budget_line(windows)
        super().__init__(
            f'context budget exhausted: history {history_tokens:,} + per-request '
            f'overhead {reserved_tokens:,} = {history_tokens + reserved_tokens:,} '
            f'tokens against a {model_limit:,}-token window{budgeted_on} (the '
            f'history budget is {model_limit - reserved_tokens:,}), leaving '
            f'{room:,} for the answer (the floor is {floor:,}). Mechanical '
            f'compaction had nothing left to reclaim — what remains is the turn\'s '
            f'own prompt or a single oversized message. Shorten the prompt, raise '
            f'the window, or trim the failover chain.'
        )


def _budget_line(windows: tuple[tuple[str, int], ...]) -> str:
    """` (smallest of the failover chain: a 262,144, b 128,000)`, or ''.

    #467 sizes the budget to the smallest window in the failover chain, so a
    local model's larger window is not what the guard enforces. Naming the
    members turns "why am I refused at 128,000 on a 262,144 model" into a fact
    the operator can act on instead of a number to hunt for.
    """
    if len(windows) < 2:
        return ''
    parts = ', '.join(f'{name} {window:,}' for name, window in windows)
    if len(windows) == 2:
        return f' (smallest of the failover chain: {parts})'
    return f' (smallest of the failover chain of {len(windows)}: {parts})'


#: How an exceeded context window is worded, per provider family. pydantic-ai
#: raises `ModelContextWindowExceededError` only for the phrasings it knows
#: (`maximum context length`, `reduce the length of the messages`); every other
#: server's overflow arrives as a plain 400 `ModelRequestRejectedError`.
OVERFLOW_PHRASES = (
    'exceeds the context window',        # observed: the local strata server
    'exceed_context_size_error',          # llama.cpp ≤ b4xxx
    'exceeds the available context size',  # llama.cpp
    'maximum context length',             # OpenAI
    'context_length_exceeded',            # OpenAI error code
    'reduce the length of the messages',  # OpenRouter, vLLM, Groq
)

#: The provider reports the two numbers that make a trim target computable.
#: Magnitude words it `prompt is too long: 400016 tokens leave no generation
#: capacity in a 262144-token context`: the window comes before the word.
_PROMPT_TOKENS = re.compile(
    r'prompt (?:is too long: )?\(?(\d+)(?: tokens)?\)?'
)
_WINDOW_TOKENS = re.compile(
    r'(?:context(?:\s+(?:window|length))?\s*(?:is|of)?\s*\(?'
    r'|(?=\d+-token context))(\d{3,})\)?'
)
_ANY_TOKENS = re.compile(r'(\d{3,})\s*tokens')


@dataclass(frozen=True)
class ContextOverflow:
    """A provider rejection caused by the request exceeding the window (#466).

    `prompt_tokens`/`window` are the provider's own numbers when it reported
    them (llama.cpp does: `prompt (153021 tokens)` against `context (131072)`),
    and `None` when it did not — the trim then falls back to a fraction.
    """

    prompt_tokens: int | None
    window: int | None
    detail: str


def _first(pattern: re.Pattern[str], text: str) -> int | None:
    found = pattern.search(text)
    return int(found.group(1)) if found else None


def failure_roots(exc: BaseException) -> list[BaseException]:
    """The failure(s) a run actually died of, not the chain that carried them.

    A configured fallback reports every failure as one exception group ("All
    models from FallbackModel failed (2 sub-exceptions)"), which names neither
    the cause nor the fix. Measured: with the chain armed, a model-request
    timeout and a tool-origin "command timed out after 300s" both arrived as
    that summary, so the operator lost the cause *and* the auto-resume
    predicate - which matches the model-request wording - stopped recognising
    a transport timeout at all.

    One walk for every caller that asks "what went wrong": the worker's
    RUN_ERROR text, its resume predicate, and the output-limit retry.
    """
    members = getattr(exc, 'exceptions', None)
    if not members:
        return [exc]
    roots: list[BaseException] = []
    for member in members:
        roots.extend(failure_roots(member))
    return roots or [exc]


def failure_text(exc: BaseException) -> str:
    """`Type: message` of what went wrong, each distinct cause once.

    With a backup model armed the group's own message is "All models from
    FallbackModel failed", which tells the reader nothing.
    """
    return '; '.join(dict.fromkeys(
        f'{type(root).__name__}: {root}' for root in failure_roots(exc)))


def output_token_limit_from(exc: BaseException) -> bool:
    """True when the model spent the whole completion allowance and said nothing.

    The second way a window runs out (R111 #488). A provider-reported prompt
    overflow is one (`context_overflow_from`); this is the other: the request
    fitted, the model was given a `max_tokens`, and it used all of it before
    producing a usable part - on a thinking model, on thinking alone. Measured
    on run 2bec7ce1fab441fb: `Model token limit (25100) exceeded before any
    response was generated`, where 25,100 was our own clamped `max_tokens`,
    not a provider limit and not a configured number.

    `IncompleteToolCall` is deliberately excluded: it subclasses
    `OutputTokenLimitExceeded` but a tool call cut off mid-arguments is not
    fixed by trimming history, and retrying it would spend a request to find
    the same wall.
    """
    from pydantic_ai.exceptions import (
        IncompleteToolCall,
        OutputTokenLimitExceeded,
    )

    for root in failure_roots(exc):
        if isinstance(root, OutputTokenLimitExceeded) and not isinstance(
            root, IncompleteToolCall
        ):
            return True
    return False


def context_overflow_from(exc: BaseException) -> ContextOverflow | None:
    """The overflow this provider exception reports, or None.

    Two routes, because the exception type alone is not enough: pydantic-ai
    raises `ModelContextWindowExceededError` only for phrasings it recognises,
    and the servers we run locally word it their own way — the local strata
    server answers `400 ... request exceeds the context window: prompt (153021
    tokens) leaves no room to answer in the context (131072)`, which pydantic-ai
    classifies as a plain `ModelRequestRejectedError`. Matching the provider's
    text is therefore load-bearing, not defensive.

    Only provider errors are considered (`ModelAPIError`): a tool's own message
    mentioning "context window" is not a provider rejection.
    """
    from pydantic_ai.exceptions import (
        ModelAPIError,
        ModelContextWindowExceededError,
    )

    if not isinstance(exc, ModelAPIError):
        return None
    text = str(exc)
    lowered = text.lower()
    typed = isinstance(exc, ModelContextWindowExceededError)
    if not typed and not any(p in lowered for p in OVERFLOW_PHRASES):
        return None
    prompt = _first(_PROMPT_TOKENS, text)
    window = _first(_WINDOW_TOKENS, lowered)
    if window is None:
        window = _first(_ANY_TOKENS, text)
    return ContextOverflow(
        prompt_tokens=prompt, window=window, detail=text[:500],
    )
