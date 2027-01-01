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
behind the agent's back is never read from the memo. Identical reads issued at
the same moment share one real read, and a read that was running while an edit
happened is not remembered.
"""

from __future__ import annotations

import asyncio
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

    One response can carry the same read many times at once (a turn emitted
    1485 identical `read_file` calls): the later identical calls await the read
    already running instead of starting their own. And a read that was running
    while something else ran is not remembered at all - the epoch it started in
    is gone by the time it answers, so the read after an edit is a real read.
    """

    ttl_seconds: float = DEDUP_TTL_SECONDS
    _seen: dict = field(default_factory=dict, compare=False, repr=False)
    _inflight: dict = field(default_factory=dict, compare=False, repr=False)
    _epoch: int = field(default=0, compare=False, repr=False)

    async def _read(self, key, name, tool_args, ctx, tool, epoch):
        """One real read; remembered only if nothing else ran meanwhile."""
        result = await super().call_tool(name, tool_args, ctx, tool)
        if self._epoch == epoch:
            self._seen[key] = (_now(), result)
        return result

    async def call_tool(self, name, tool_args, ctx, tool):
        if name not in READ_ONLY_TOOLS:
            # Anything that is not a read-only call may have changed the tree:
            # forget the memo, and neither join nor remember a read that was
            # still running in the old epoch.
            self._epoch += 1
            self._seen.clear()
            self._inflight.clear()
            return await super().call_tool(name, tool_args, ctx, tool)
        key = _key(name, tool_args)
        hit = self._seen.get(key)
        if hit is not None and _now() - hit[0] < self.ttl_seconds:
            return hit[1]
        running = self._inflight.get(key)
        if running is not None:
            return await running
        task = asyncio.ensure_future(
            self._read(key, name, tool_args, ctx, tool, self._epoch))
        self._inflight[key] = task
        try:
            return await task
        finally:
            if self._inflight.get(key) is task:
                del self._inflight[key]


def read_dedup_toolset(
    toolsets: AbstractToolset[Any] | list[AbstractToolset[Any]],
    ttl_seconds: float = DEDUP_TTL_SECONDS,
) -> ReadDedupToolset:
    """Wrap a single toolset or a list into one `ReadDedupToolset`."""
    if isinstance(toolsets, AbstractToolset):
        return ReadDedupToolset(wrapped=toolsets, ttl_seconds=ttl_seconds)
    return ReadDedupToolset(
        wrapped=CombinedToolset(list(toolsets)), ttl_seconds=ttl_seconds)
