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
"""#464: the context reserve charges what is sent, not what is registered.

Deferring schemas is only half the fix. The reserve is measured from
`AbstractToolset.get_tools`, which still LISTS deferred tools — so without
this rule the budget would keep charging the tax the deferral removed, and
the saving would be invisible exactly where it matters (a small window
refusing a request it could serve).
"""

from __future__ import annotations

import asyncio

from pydantic_ai.models.function import FunctionModel
from pydantic_ai.toolsets import DeferredLoadingToolset, FunctionToolset

from codingdude.context import ContextManager
from codingdude.tool_errors import error_feedback_toolset
from codingdude.tooloverhead import tool_schema_tokens


def _big_schema_tool(toolset_name: str) -> FunctionToolset:
    """A tool whose schema is expensive — the shape of an MCP tool."""

    def mcp_tool(alpha: str, beta: str, gamma: str) -> str:
        """An MCP-shaped tool with a wide schema.

        Args:
            alpha: first parameter, described at length to add schema weight.
            beta: second parameter, described at length to add schema weight.
            gamma: third parameter, described at length to add schema weight.
        """
        return f'{toolset_name}:{alpha}:{beta}:{gamma}'

    return FunctionToolset([mcp_tool], id=toolset_name)


def _model() -> FunctionModel:
    from pydantic_ai.messages import ModelResponse, TextPart

    return FunctionModel(
        lambda messages, info: ModelResponse(parts=[TextPart(content='ok')]),
        model_name='local-model',
    )


def _measure(toolsets, cm=None):
    return asyncio.run(
        tool_schema_tokens(toolsets, _model(), cm or ContextManager()),
    )


def test_a_deferred_toolset_costs_nothing_until_revealed():
    plain = _measure([_big_schema_tool('mcp')])
    assert plain.tokens > 0
    assert plain.deferred_count == 0

    deferred = _measure([DeferredLoadingToolset(_big_schema_tool('mcp'))])
    assert deferred.tokens == 0
    assert deferred.deferred_count == plain.tool_count


def test_a_visible_toolset_is_still_charged_alongside_deferred_ones():
    """The whole surface is not exempt — only the held-back part."""
    overhead = _measure([
        DeferredLoadingToolset(_big_schema_tool('mcp')),
        _big_schema_tool('own'),
    ])
    assert overhead.tokens > 0
    assert overhead.tool_count >= 1
    assert overhead.deferred_count >= 1


def test_deferral_survives_the_error_feedback_wrapper():
    """The composition the run actually uses: plugin toolsets are wrapped in
    `error_feedback_toolset` before the reserve is measured. A wrapper that
    dropped `defer_loading` would silently restore the full tax."""
    wrapped = error_feedback_toolset([DeferredLoadingToolset(_big_schema_tool('mcp'))])
    overhead = _measure([wrapped])
    assert overhead.deferred_count >= 1
    assert overhead.tokens == 0


def test_a_deferred_tool_is_still_reachable_by_search():
    """The load-bearing assumption: deferral trades tax for a discovery step,
    not reach. If `search_tools` were not presented, deferring MCP schemas
    would silently remove MCP from the run — the opposite of #464's intent."""
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    def hidden_tool(q: str) -> str:
        """Search the code graph for a symbol."""
        return f'found: {q}'

    def scripted(messages, info):
        returns = [
            p for m in messages for p in m.parts
            if getattr(p, 'part_kind', '') == 'tool-return'
        ]
        if not returns:
            return ModelResponse(parts=[
                ToolCallPart(tool_name='search_tools',
                             args={'queries': ['search the code graph']}),
            ])
        if len(returns) == 1:
            return ModelResponse(parts=[
                ToolCallPart(tool_name='hidden_tool', args={'q': 'Engine'}),
            ])
        return ModelResponse(parts=[TextPart(content='DISCOVERY-WORKED')])

    agent = Agent(
        model=FunctionModel(scripted, model_name='local-model'),
        toolsets=[error_feedback_toolset([
            DeferredLoadingToolset(FunctionToolset([hidden_tool], id='mcp')),
        ])],
    )
    result = asyncio.run(agent.run('find the Engine class'))
    assert result.output == 'DISCOVERY-WORKED'
