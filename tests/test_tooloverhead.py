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
"""Tool schema cost: the reserve must see what rides every request (R106 #462)."""

from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, FunctionToolset

from codingdude.context import ContextManager
from codingdude.tooloverhead import tool_definition_text, tool_schema_tokens


def greet(a: int) -> str:
    """Greet one thing."""
    return str(a)


def summarise(text: str, limit: int) -> str:
    """Summarise text to a length, which is what its docstring says it does."""
    return text[:limit]


class BrokenToolset(AbstractToolset):
    """A toolset whose tool list cannot be read (dead MCP server)."""

    @property
    def id(self) -> str:
        return 'broken'

    async def get_tools(self, ctx):
        raise RuntimeError('mcp server gone')

    async def call_tool(self, name, tool_args, ctx, tool):
        raise AssertionError('never reached: the list fails first')


async def test_every_tool_of_every_toolset_is_counted():
    toolsets = [
        FunctionToolset([greet]),
        CombinedToolset([FunctionToolset([summarise])]),
    ]

    cost = await tool_schema_tokens(toolsets, TestModel(), ContextManager())

    assert cost.tool_count == 2
    assert cost.tokens > 0
    assert cost.failures == ()


async def test_more_schema_costs_more():
    one = await tool_schema_tokens(
        [FunctionToolset([greet])], TestModel(), ContextManager(),
    )
    two = await tool_schema_tokens(
        [FunctionToolset([greet, summarise])], TestModel(), ContextManager(),
    )

    assert two.tokens > one.tokens


async def test_definition_text_carries_name_description_and_schema():
    tools = await FunctionToolset([summarise]).get_tools(_ctx())

    text = tool_definition_text(tools['summarise'].tool_def)

    assert 'summarise' in text
    assert 'Summarise text to a length' in text
    assert 'parameters' in text or 'properties' in text


async def test_unreadable_toolset_is_reported_not_fatal():
    """A dead MCP server must cost its own schemas, not the run (#462)."""
    cost = await tool_schema_tokens(
        [BrokenToolset(), FunctionToolset([greet])], TestModel(), ContextManager(),
    )

    assert cost.tool_count == 1  # the healthy toolset still counts
    assert cost.tokens > 0
    assert len(cost.failures) == 1
    name, error = cost.failures[0]
    assert name == 'BrokenToolset'
    assert 'mcp server gone' in error


async def test_no_toolsets_costs_nothing():
    cost = await tool_schema_tokens(None, TestModel(), ContextManager())

    assert (cost.tokens, cost.tool_count, cost.failures) == (0, 0, ())


def _ctx():
    from pydantic_ai import RunContext, RunUsage

    return RunContext(deps=None, model=TestModel(), usage=RunUsage())
