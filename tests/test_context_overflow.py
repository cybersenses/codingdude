# CodingDude - a personal coding agent.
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
"""#466: recognise a real provider overflow and trim once instead of dying.

The detector exists because the exception TYPE is not enough: pydantic-ai
raises `ModelContextWindowExceededError` only for the phrasings it knows, and
the local strata server words an overflow its own way. The body below is the
verbatim response observed from `http://127.0.0.1:8080` for a 153k-token
prompt against a 131,072-token window (`.scratch/probe_overflow_type.py`).
"""

from __future__ import annotations

from pydantic_ai.exceptions import (
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelRateLimitError,
)

from codingdude.errors import context_overflow_from

OBSERVED_BODY = {
    'type': 'invalid_request_error',
    'message': (
        'request exceeds the context window: prompt (153021 tokens) leaves '
        'no room to answer in the context (131072); requests are never '
        'truncated'
    ),
}


def _observed() -> ModelHTTPError:
    return ModelHTTPError(
        status_code=400, model_name='inkling-2-mini-sq-10', body=OBSERVED_BODY,
    )


def test_observed_local_overflow_is_recognised() -> None:
    """The real 400 from the local server, verbatim — not a model of it."""
    overflow = context_overflow_from(_observed())
    assert overflow is not None
    assert overflow.prompt_tokens == 153021
    assert overflow.window == 131072


def test_typed_overflow_needs_no_text_match() -> None:
    overflow = context_overflow_from(
        ModelContextWindowExceededError(
            model_name='gpt-x', message='reduce the length of the messages',
        )
    )
    assert overflow is not None
    assert overflow.window is None  # no number in the text: fraction fallback


def test_openai_wording_is_recognised() -> None:
    exc = ModelHTTPError(
        status_code=400,
        model_name='gpt-x',
        body={'message': "This model's maximum context length is 8192 tokens."},
    )
    overflow = context_overflow_from(exc)
    assert overflow is not None
    assert overflow.window == 8192


def test_other_provider_errors_are_not_overflows() -> None:
    """A rate limit is not an overflow: retrying it trimmed would lose context
    for nothing, and the failure is not about size at all."""
    rate_limited = ModelRateLimitError(model_name='gpt-x', message='slow down')
    assert context_overflow_from(rate_limited) is None


def test_non_provider_exceptions_are_not_overflows() -> None:
    """A tool's message mentioning a context window is not a provider rejection."""
    assert context_overflow_from(ValueError('maximum context length')) is None
