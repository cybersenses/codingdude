# CodingDude — a personal coding agent.
# Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or (at
# your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
# or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""An identical read-only call in one response runs once (#502).

One model turn emitted 1485 identical `read_file` calls inside three seconds.
"""

from __future__ import annotations

import asyncio

from pydantic_ai.toolsets import FunctionToolset

from codingdude import read_dedup
from codingdude.read_dedup import READ_ONLY_TOOLS, read_dedup_toolset


def _ctx():
    from pydantic_ai._run_context import RunContext
    from pydantic_ai.usage import RunUsage

    return RunContext(
        deps=None, model=None, usage=RunUsage(), messages=[], tracer=None,
        retries={}, workspace=None,
    )


def _call(wrapped, name: str, **args):
    async def go():
        ctx = _ctx()
        tools = await wrapped.get_tools(ctx)
        return await wrapped.call_tool(name, args, ctx=ctx, tool=tools[name])

    return asyncio.run(go())


class _Counter:
    """A toolset whose reads are counted, so a repeat is visible."""

    def __init__(self) -> None:
        self.reads: list[str] = []
        self.edits: list[str] = []

        def read_file(path: str) -> str:
            """Read a file."""
            self.reads.append(path)
            return f'contents of {path}'

        def edit_file(path: str) -> str:
            """Edit a file."""
            self.edits.append(path)
            return f'edited {path}'

        self.toolset = FunctionToolset([read_file, edit_file])


def test_the_same_read_twice_is_one_call():
    counter = _Counter()
    wrapped = read_dedup_toolset([counter.toolset])

    first = _call(wrapped, 'read_file', path='a.py')
    second = _call(wrapped, 'read_file', path='a.py')

    assert first == second == 'contents of a.py'
    assert counter.reads == ['a.py']


def test_a_different_argument_is_a_different_read():
    counter = _Counter()
    wrapped = read_dedup_toolset([counter.toolset])

    _call(wrapped, 'read_file', path='a.py')
    _call(wrapped, 'read_file', path='b.py')

    assert counter.reads == ['a.py', 'b.py']


def test_an_edit_forgets_what_was_read_before_it():
    counter = _Counter()
    wrapped = read_dedup_toolset([counter.toolset])

    _call(wrapped, 'read_file', path='a.py')
    _call(wrapped, 'edit_file', path='a.py')
    _call(wrapped, 'read_file', path='a.py')

    assert counter.edits == ['a.py']
    assert counter.reads == ['a.py', 'a.py'], (
        'a read after an edit must be a real read'
    )


def test_a_memo_older_than_the_ttl_is_not_reused(monkeypatch):
    counter = _Counter()
    clock = [100.0]
    monkeypatch.setattr(read_dedup, '_now', lambda: clock[0])
    wrapped = read_dedup_toolset([counter.toolset], ttl_seconds=60.0)

    _call(wrapped, 'read_file', path='a.py')
    clock[0] += 61.0
    _call(wrapped, 'read_file', path='a.py')

    assert counter.reads == ['a.py', 'a.py']


def test_the_read_only_set_is_the_file_reads():
    assert {'read_file', 'grep', 'glob', 'list_dir'} <= READ_ONLY_TOOLS
    assert 'edit_file' not in READ_ONLY_TOOLS
    assert 'shell' not in READ_ONLY_TOOLS


def test_twenty_identical_reads_at_once_cost_one_real_read():
    async def go():
        reads: list[str] = []

        async def read_file(path: str) -> str:
            """Read a file."""
            reads.append(path)
            await asyncio.sleep(0)
            return f'contents of {path}'

        wrapped = read_dedup_toolset([FunctionToolset([read_file])])

        async def one():
            ctx = _ctx()
            tools = await wrapped.get_tools(ctx)
            return await wrapped.call_tool(
                'read_file', {'path': 'a.py'}, ctx=ctx, tool=tools['read_file'])

        results = await asyncio.gather(*(one() for _ in range(20)))
        return reads, results

    reads, results = asyncio.run(go())

    assert reads == ['a.py'], (
        f'20 identical reads in one response must be one real read, got {len(reads)}'
    )
    assert set(results) == {'contents of a.py'}


def test_a_read_running_during_an_edit_is_not_remembered():
    async def go():
        reads: list[str] = []
        edits: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def read_file(path: str) -> str:
            """Read a file."""
            reads.append(path)
            started.set()
            await release.wait()
            return f'contents v{len(edits) + 1} of {path}'

        async def edit_file(path: str) -> str:
            """Edit a file."""
            edits.append(path)
            return f'edited {path}'

        wrapped = read_dedup_toolset([FunctionToolset([read_file, edit_file])])

        async def call(name: str, **args):
            ctx = _ctx()
            tools = await wrapped.get_tools(ctx)
            return await wrapped.call_tool(name, args, ctx=ctx, tool=tools[name])

        first = asyncio.create_task(call('read_file', path='a.py'))
        await started.wait()
        await call('edit_file', path='a.py')
        release.set()
        await first
        after = await call('read_file', path='a.py')
        return reads, after

    reads, after = asyncio.run(go())

    assert len(reads) == 2, (
        'the read that straddled the edit must not be remembered'
    )
    assert after == 'contents v2 of a.py'
