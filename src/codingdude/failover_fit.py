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
"""Make a failover member fit a request into its own window.

A run is budgeted for the model that answers first. Sizing it for the smallest
model in the chain instead made every run pay for a failover that rarely
happens: a 262,144-token gemma ran on 128,000 because of its fallback. So each
fallback carries its own budget, and shrinks the request only when it is really
the one serving it.
"""
from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any

from pydantic_ai.models import ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel

logger = logging.getLogger(__name__)


class FitsOwnWindow(WrapperModel):
    """A fallback model that trims what the primary's larger window allowed."""

    def __init__(self, wrapped, models,
                 traced: Callable[[dict], None] | None = None) -> None:
        super().__init__(wrapped)
        self._models = models
        self._traced = traced

    def _fit(self, messages: list, settings: Any,
             params: ModelRequestParameters) -> tuple[list, Any]:
        """The messages and settings this model can take.

        Best-effort: if the budget cannot be worked out the request goes out
        unchanged and the provider arbitrates. Nothing here is persisted.
        """
        from .context import completion_limit_for, mechanical_compact
        from .run_pipeline import one_shot_context_manager
        from .tooloverhead import tool_definition_text

        try:
            cm = one_shot_context_manager(
                self._models, self.wrapped,
                thinking=(settings or {}).get('thinking'),
            )
            instructions = next(
                (text for m in reversed(messages)
                 if (text := getattr(m, 'instructions', None))), '')
            cm.reserve(cm.estimate_tokens(instructions) + sum(
                cm.estimate_tokens(tool_definition_text(tool))
                for tool in (*params.function_tools, *params.output_tools)
            ))
            before = cm.usage(messages)
            if before.needs_compaction:
                messages, cleared = mechanical_compact(
                    messages, cm, drop_oldest=True)
                if self._traced:
                    self._traced({
                        'type': 'CONTEXT_COMPACTED',
                        'reason': 'failover to a smaller window',
                        'model': self.model_name,
                        'cleared': cleared,
                        'before_tokens': before.total_tokens,
                        'after_tokens': cm.total_tokens(messages),
                        'model_limit': cm.model_limit,
                        'reserved_tokens': cm.reserved,
                        'history_budget': cm.available,
                        'history_target': cm.history_target,
                    })
            requested = (settings or {}).get('max_tokens')
            room = cm.room_after(cm.total_tokens(messages))
            if requested and room > 0:
                cap = completion_limit_for(self.model_name) or requested
                settings = {**settings, 'max_tokens': min(requested, room, cap)}
        except Exception as exc:  # noqa: BLE001 - a guard must not kill runs
            logger.warning('failover request not fitted: %s', exc)
        return messages, settings

    async def request(self, messages, model_settings, model_request_parameters):
        messages, model_settings = self._fit(
            messages, model_settings, model_request_parameters)
        return await self.wrapped.request(
            messages, model_settings, model_request_parameters)

    @asynccontextmanager
    async def request_stream(
        self, messages, model_settings, model_request_parameters,
        run_context=None,
    ) -> AsyncGenerator[StreamedResponse]:
        messages, model_settings = self._fit(
            messages, model_settings, model_request_parameters)
        async with self.wrapped.request_stream(
            messages, model_settings, model_request_parameters, run_context,
        ) as response:
            yield response
