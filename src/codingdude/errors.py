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
_PROMPT_TOKENS = re.compile(r'prompt \(?(\d+)(?: tokens)?\)?')
_WINDOW_TOKENS = re.compile(
    r'context(?:\s+(?:window|length))?\s*(?:is|of)?\s*\(?(\d{3,})\)?'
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
