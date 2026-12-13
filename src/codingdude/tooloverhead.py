"""Fixed per-request cost of the tool definitions (R106 #462).

pydantic-ai sends every registered tool's definition — name, description and
JSON-schema parameters — on *every* request, and no message in the history
accounts for it. On a local `qwen3-8b` (`n_ctx` 40,960) a five-word prompt
with 3,586 tokens of history went out as 45,291 tokens: roughly 31.8k of it
tool schemas that the context reserve never charged, so the compaction guard
budgeted a window that was already spent before the first message.

The measurement walks the seam pydantic-ai itself uses —
`AbstractToolset.get_tools(ctx)` — and estimates the text of each `ToolDef`
it returns. MCP toolsets are already entered and their tool list cached by
`mcp_config.verify_mcp_toolsets`, so this adds no round trip; a toolset that
cannot be enumerated contributes nothing and is reported back to the caller
instead of failing the run.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic_ai import RunContext, RunUsage
from pydantic_ai.models import Model
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset

from .context import ContextManager


@dataclass(frozen=True)
class ToolOverhead:
    """Estimated wire cost of the tool definitions for one run."""

    tokens: int = 0
    tool_count: int = 0
    #: Tools held back by deferred loading — real tools, zero wire cost until
    #: the model reveals them (#464).
    deferred_count: int = 0
    #: (toolset class name, error) for every toolset that could not be read.
    failures: tuple[tuple[str, str], ...] = ()


def tool_definition_text(tool_def: ToolDefinition) -> str:
    """The text a provider receives for one tool definition.

    Name, description and the JSON schema are what pydantic-ai serialises
    into the request; the schema is the bulk of it, which is why the
    estimator's 1.11 measured bias on JSON is the relevant calibration.
    """
    schema = json.dumps(
        tool_def.parameters_json_schema, ensure_ascii=False, default=str,
    )
    return f'{tool_def.name}\n{tool_def.description or ""}\n{schema}'


async def tool_schema_tokens(
    toolsets: Sequence[AbstractToolset] | None,
    model: Model,
    cm: ContextManager,
) -> ToolOverhead:
    """Estimate the tokens the tool definitions add to every request.

    `toolsets` must be the list the agent is built with — wrappers delegate
    `get_tools`, so one entry can expose every inner tool.
    """
    ctx: RunContext[None] = RunContext(deps=None, model=model, usage=RunUsage())
    tokens = 0
    count = 0
    deferred = 0
    failures: list[tuple[str, str]] = []
    for toolset in toolsets or ():
        try:
            tools = await toolset.get_tools(ctx)
        except Exception as exc:  # noqa: BLE001 — one unreadable toolset must
            # not cost the run: its schemas go uncounted (the caller logs it)
            # and the reserve falls short by that much, which the guard's
            # threshold still catches.
            failures.append(
                (type(toolset).__name__, f'{type(exc).__name__}: {exc}'),
            )
            continue
        for tool in tools.values():
            # #464: a deferred definition is NOT on the wire until the model
            # reveals it — charging it would keep the very cost the deferral
            # removes, and the budget would never show the saving.
            if getattr(tool.tool_def, 'defer_loading', False):
                deferred += 1
                continue
            tokens += cm.estimate_tokens(tool_definition_text(tool.tool_def))
            count += 1
    return ToolOverhead(
        tokens=tokens, tool_count=count, deferred_count=deferred,
        failures=tuple(failures),
    )
