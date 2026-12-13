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
"""#461: the reviewer survives the repository it is asked to read.

The failure this pins is measured, not imagined: the pre-push review died with
`400 ... n_prompt_tokens: 47224, n_ctx: 40960` and reported "REVIEW FAILED",
because `read_file` returns up to 256 KB per call (`tools.MAX_READ_BYTES`) and
one-shot agents carried no context accounting at all — no budget, no guard, no
bounded tool output.

The model here stands in for the small-window provider: it refuses any request
whose content exceeds the window it reports.
"""

from __future__ import annotations

import asyncio

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from codingdude.config import load_config
from codingdude.engine import Engine

#: What the stand-in provider accepts, in message characters (~4 chars/token).
WINDOW_CHARS = 50_000


def _content_chars(messages) -> int:
    return sum(
        len(p.content) for m in messages for p in m.parts
        if isinstance(getattr(p, 'content', None), str)
    )


def _small_window_model() -> FunctionModel:
    """Reads the file, then reports — refusing anything over its window."""

    def respond(messages, info):
        if _content_chars(messages) > WINDOW_CHARS:
            raise ModelHTTPError(
                status_code=400,
                model_name='local-reviewer',
                body={'message': (
                    'request exceeds the context window: prompt '
                    f'({_content_chars(messages) // 4} tokens) leaves no room '
                    'to answer in the context (4096)'
                )},
            )
        already_read = any(
            getattr(p, 'part_kind', '') == 'tool-return'
            for m in messages for p in m.parts
        )
        if not already_read:
            return ModelResponse(parts=[
                ToolCallPart(tool_name='read_file', args={'path': 'huge.py'}),
            ])
        return ModelResponse(parts=[TextPart(content='REVIEWER-VERDICT')])

    return FunctionModel(respond, model_name='local-reviewer')


def test_a_big_file_does_not_exceed_the_reviewers_window(db, workdir):
    """One `read_file` of a large file must not blow a small window.

    Without bounded tool output this request carries the whole 256 KB return
    (~64k tokens) and the stand-in provider refuses it — the observed failure.
    """
    (workdir / 'huge.py').write_text('x = 1  # filler\n' * 20_000, encoding='utf-8')
    session_id = db.create_session(str(workdir), title='t')
    engine = Engine(config=load_config(), db=db, extraction_model=_small_window_model())

    verdict = asyncio.run(engine.review(session_id))

    assert 'REVIEW FAILED' not in verdict
    assert 'REVIEWER-VERDICT' in verdict
