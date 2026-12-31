# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or (at
# your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""An identical read-only tool call runs once, not once per repeat (#502).

One model turn emitted 1485 identical `read_file` calls inside three seconds,
each answered from the same unchanged file: 44 minutes of the month's tool time
in calls that returned a result the agent had already been given. A read is
memoised here for the same name and arguments; any other tool call - an edit, a
shell command - forgets the memo, and so does the TTL, so a tree that changed
behind the agent's back is never read from the memo.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai.toolsets import AbstractToolset, CombinedToolset, WrapperToolset

#: The tools whose answer cannot change while nothing in the tree has changed.
READ_ONLY_TOOLS: frozenset[str] = frozenset({
    'read_file', 'list_dir', 'grep', 'glob', 'find_definition',
})

#: How long one remembered read stays valid, in seconds. A write through the
#: same toolset forgets the memo at once; the TTL bounds what a change made
#: from outside the agent (a shell command, another process) can stale.
DEDUP_TTL_SECONDS = 120.0

#: The clock the TTL is measured with; a seam the tests can drive.
_now = time.monotonic


def _key(name: str, tool_args: Any) -> tuple[str, str]:
    """One hashable identity for a call: the tool name and its exact args."""
    try:
        args = json.dumps(tool_args, sort_keys=True, default=str)
    except (TypeError, ValueError):  # pragma: no cover - str() is the fallback
        args = repr(tool_args)
    return name, args


@dataclass
class ReadDedupToolset(WrapperToolset[Any]):
    """Wrapper: repeat an identical read-only call, get the first result.

    A dataclass like `CoveringToolset`: `dataclasses.replace` rebuilds the tree
    by its own fields, so the memo is a field with `compare=False`.
    """

    ttl_seconds: float = DEDUP_TTL_SECONDS
    _seen: dict = field(default_factory=dict, compare=False, repr=False)

    async def call_tool(self, name, tool_args, ctx, tool):
        key = _key(name, tool_args)
        if name in READ_ONLY_TOOLS:
            hit = self._seen.get(key)
            if hit is not None and _now() - hit[0] < self.ttl_seconds:
                return hit[1]
        result = await super().call_tool(name, tool_args, ctx, tool)
        if name in READ_ONLY_TOOLS:
            self._seen[key] = (_now(), result)
            return result
        # Anything that is not a read-only call may have changed the tree.
        self._seen.clear()
        return result


def read_dedup_toolset(
    toolsets: AbstractToolset[Any] | list[AbstractToolset[Any]],
    ttl_seconds: float = DEDUP_TTL_SECONDS,
) -> ReadDedupToolset:
    """Wrap a single toolset or a list into one `ReadDedupToolset`."""
    if isinstance(toolsets, AbstractToolset):
        return ReadDedupToolset(wrapped=toolsets, ttl_seconds=ttl_seconds)
    return ReadDedupToolset(
        wrapped=CombinedToolset(list(toolsets)), ttl_seconds=ttl_seconds)
