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
