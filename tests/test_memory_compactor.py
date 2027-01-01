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
"""Memory compactor (R107-2 / R107-3): archival compaction of history and memory."""

import asyncio

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolReturnPart,
    UserPromptPart,
)

from codingdude.memory import MemoryStore
from codingdude.memory_archive import MemoryArchiveStore
from codingdude.memory_compactor import (
    STUB_PREFIX,
    MemoryCompactor,
    archive_stub,
)
from codingdude.messages import decode_messages, encode_messages


def _thinking(text: str) -> ModelResponse:
    return ModelResponse(parts=[ThinkingPart(content=text)])


def _persist(db, session_id: str, messages) -> None:
    db.replace_messages(session_id, [encode_messages([m]) for m in messages])


def _payloads(db, session_id: str) -> list:
    return decode_messages(db.load_messages(session_id))


def _long(word: str, size: int = 400) -> str:
    return f'{word} ' + 'x' * size + f' {word}'


def _run(db, session_id: str) -> None:
    db.record_run_start('r1', session_id)


# ---- ordering ------------------------------------------------------------


def test_the_newest_eligible_part_is_compacted_first(db, workdir):
    """Newest first, working backwards: the newest context shrinks first."""
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [
        _thinking(_long('oldest')),
        _thinking(_long('middle')),
        _thinking(_long('newest')),
    ])

    out = MemoryCompactor(db).sweep_history(batch=1, verbatim=0)

    assert out['archived'] == 1
    hits = MemoryArchiveStore(db).search('newest')
    assert [hit['id'] for hit in hits] == [1]
    parts = [msg.parts[0].content for msg in _payloads(db, session)]
    assert parts[2].startswith(STUB_PREFIX)      # the newest was stubbed
    assert not parts[0].startswith(STUB_PREFIX)  # the oldest is untouched
    assert not parts[1].startswith(STUB_PREFIX)


def test_the_verbatim_tail_of_a_session_is_left_alone(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [
        _thinking(_long('cold')),
        _thinking(_long('warm')),
        _thinking(_long('live')),
    ])

    out = MemoryCompactor(db).sweep_history(batch=10, verbatim=2)

    assert out['archived'] == 1
    parts = [msg.parts[0].content for msg in _payloads(db, session)]
    assert parts[0].startswith(STUB_PREFIX)
    assert not parts[1].startswith(STUB_PREFIX)
    assert not parts[2].startswith(STUB_PREFIX)


# ---- the archive ---------------------------------------------------------


def test_the_original_is_retained_and_the_digest_is_the_search_surface(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    original = 'the prefill took 177s at 720 tok/s because the prompt was 127k ' * 12
    _persist(db, session, [_thinking(original)])
    archive = MemoryArchiveStore(db)

    MemoryCompactor(db).sweep_history(batch=1, verbatim=0)

    hits = archive.search('prefill')
    assert len(hits) == 1
    assert 'original' not in hits[0]
    entry = archive.open(hits[0]['id'])
    assert entry['original'] == original
    assert entry['kind'] == 'thinking'
    assert entry['source'] == 'history'
    assert entry['session_id'] == session
    assert entry['workdir'] == str(workdir)
    assert entry['tokens_before'] > entry['tokens_after']


def test_a_stub_carries_the_archive_id(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [_thinking(_long('budget'))])
    archive = MemoryArchiveStore(db)

    MemoryCompactor(db).sweep_history(batch=1, verbatim=0)

    archive_id = archive.search('budget')[0]['id']
    stub = _payloads(db, session)[0].parts[0].content
    assert stub == archive_stub(archive_id, 'thinking', len(_long('budget')))


def test_a_short_part_does_not_earn_an_archive_row(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [_thinking('too short to be worth a row')])

    assert MemoryCompactor(db).sweep_history(batch=5, verbatim=0)['archived'] == 0


def test_a_second_sweep_is_a_no_op(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [_thinking(_long('budget')), _thinking(_long('window'))])
    compactor = MemoryCompactor(db)

    first = compactor.sweep_history(batch=5, verbatim=0)
    second = compactor.sweep_history(batch=5, verbatim=0)

    assert first['archived'] == 2
    assert second['archived'] == 0
    assert len(MemoryArchiveStore(db).search('budget window')) == 2


def test_a_repersisted_original_is_restubbed_not_archived_twice(db, workdir):
    """A worker writes its in-memory history back over the compaction.

    The stub is lost, the text returns at the same seq — the sweep must
    restore the SAME archive id rather than insert a second row (the archive
    is the source of truth; the live copy is just a cache).
    """
    session = db.create_session(workdir, session_id='s1')
    messages = [_thinking(_long('budget'))]
    _persist(db, session, messages)
    compactor = MemoryCompactor(db)
    compactor.sweep_history(batch=1, verbatim=0)
    archive = MemoryArchiveStore(db)
    archive_id = archive.search('budget')[0]['id']

    _persist(db, session, messages)                     # the worker re-persists
    out = compactor.sweep_history(batch=1, verbatim=0)

    assert out['archived'] == 1
    assert len(archive.search('budget')) == 1
    assert _payloads(db, session)[0].parts[0].content == archive_stub(
        archive_id, 'thinking', len(_long('budget')),
    )


# ---- the idle-session guard ----------------------------------------------


def test_a_session_with_a_run_in_flight_is_skipped(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [_thinking(_long('budget'))])
    _run(db, session)
    compactor = MemoryCompactor(db)

    assert compactor.sweep_history(batch=5, verbatim=0)['archived'] == 0

    db.record_run_end('r1', 'completed')
    assert compactor.sweep_history(batch=5, verbatim=0)['archived'] == 1


# ---- the compare-and-set --------------------------------------------------


def test_a_lost_race_leaves_no_archive_row_and_retries_next_sweep(db, workdir):
    """The worker replaced the payload between the read and the write.

    The stub is a compare-and-set on the payload that was read: a mismatch
    rolls the staged archive row back with it and the part is picked up on the
    next sweep, so a race can neither lose an original nor archive a copy of
    text that is no longer in the live history.
    """
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [_thinking(_long('raced'))])
    stale = db.load_messages(session)[0]
    _persist(db, session, [_thinking(_long('replacement'))])
    compactor = MemoryCompactor(db)
    archive = MemoryArchiveStore(db)

    done, raced = compactor.compact_message(session, str(workdir), 0, stale, 5)

    assert (done, raced) == (0, True)
    assert archive.search('raced') == []            # the staged row was rolled back
    assert compactor.sweep_history(batch=5, verbatim=0)['archived'] == 1
    assert archive.search('replacement')


# ---- the stub is a real part ----------------------------------------------


def test_the_stubbed_history_round_trips_through_pydantic_ai(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [
        ModelRequest(parts=[UserPromptPart(content='why is the prompt so big')]),
        _thinking(_long('budget')),
        ModelResponse(parts=[TextPart(content=_long('prose'))]),
        ModelRequest(parts=[ToolReturnPart(
            tool_name='grep', content=_long('returns'), tool_call_id='c1',
        )]),
    ])

    MemoryCompactor(db).sweep_history(batch=10, verbatim=0)

    rebuilt = _payloads(db, session)                 # decodes, or it raises
    assert [type(m).__name__ for m in rebuilt] == [
        'ModelRequest', 'ModelResponse', 'ModelResponse', 'ModelRequest',
    ]
    assert rebuilt[1].parts[0].part_kind == 'thinking'
    assert rebuilt[2].parts[0].part_kind == 'text'
    assert rebuilt[3].parts[0].part_kind == 'tool-return'
    assert all(
        getattr(part, 'content', '').startswith(STUB_PREFIX)
        for msg in rebuilt[1:] for part in msg.parts
    )


def test_a_user_prompt_is_never_compacted(db, workdir):
    session = db.create_session(workdir, session_id='s1')
    prompt = _long('question')
    _persist(db, session, [ModelRequest(parts=[UserPromptPart(content=prompt)])])

    assert MemoryCompactor(db).sweep_history(batch=5, verbatim=0)['archived'] == 0
    assert _payloads(db, session)[0].parts[0].content == prompt


def test_a_compacted_thinking_part_drops_its_signature(db, workdir):
    """A signature authenticates the text it was issued for."""
    session = db.create_session(workdir, session_id='s1')
    _persist(db, session, [ModelResponse(parts=[
        ThinkingPart(content=_long('budget'), signature='sig-of-original'),
    ])])

    MemoryCompactor(db).sweep_history(batch=1, verbatim=0)

    part = _payloads(db, session)[0].parts[0]
    assert part.signature is None
    assert part.content.startswith(STUB_PREFIX)


# ---- the always-on loop (ADR #207) ----------------------------------------


async def test_the_server_loop_compacts_without_anyone_awaiting_it(
    db, workdir, home, monkeypatch, caplog,
):
    """R107-2: a sweep happens between turns, in its own loop."""
    import codingdude.server as srv

    monkeypatch.setattr(srv, '_COMPACTOR_INTERVAL_S', 0.0)
    session = db.create_session(workdir, session_id='s1')
    # Past the verbatim tail: the loop sweeps with the shipping defaults, and
    # the newest messages are the ones the next request carries anyway.
    _persist(db, session, [_thinking(_long('budget'))] * 12)

    task = asyncio.create_task(srv._run_memory_compactor(db, home))
    try:
        # The sweep runs on a worker thread, so it is never synchronous with
        # the loop: poll, with room for a loaded suite, and surface the loop's
        # own log if it never lands. The assertion below reads the oldest
        # message, which is written last (one message per transaction, newest
        # first), so wait for the stubbed payload itself, not for the first
        # archive row.
        for _ in range(400):
            await asyncio.sleep(0.05)
            if _payloads(db, session)[0].parts[0].content.startswith(STUB_PREFIX):
                break
    finally:
        task.cancel()

    assert MemoryArchiveStore(db).search('budget'), caplog.text
    assert _payloads(db, session)[0].parts[0].content.startswith(STUB_PREFIX)


# ---- the memory source (R107-3) -------------------------------------------


def test_a_digest_is_written_for_a_fact_and_for_a_solution(db):
    memories = MemoryStore(db)
    fact = memories.add('use uv, never pip, in this repository', scope='global')
    solution = memories.add(
        'Problem: the worker never booted\nSolution: the janitor terminates it',
        scope='workdir', workdir='C:/proj', kind='solution',
    )
    archive = MemoryArchiveStore(db)

    out = MemoryCompactor(db).sweep_memory_rows(batch=10)

    assert out['memory_archived'] == 2
    by_ref = {entry['source_ref']: entry for entry in (
        archive.open(archive.search('pip')[0]['id']),
        archive.open(archive.search('janitor')[0]['id']),
    )}
    assert set(by_ref) == {f'memory:{fact}', f'memory:{solution}'}
    assert by_ref[f'memory:{fact}']['kind'] == 'fact'
    assert by_ref[f'memory:{solution}']['kind'] == 'solution'
    assert by_ref[f'memory:{fact}']['original'] == (
        'use uv, never pip, in this repository'
    )
    assert by_ref[f'memory:{solution}']['digest'] == (
        'Problem: the worker never booted Solution: the janitor terminates it'
    )


def test_a_memory_row_rewritten_mid_sweep_is_retried_next_sweep(db, monkeypatch):
    """The CAS rule applies to the memory source too (R107-3).

    `record_solution` refines a row in place; a sweep that archived the text it
    read and committed would store a stale original for good, because
    `pending()` excludes the id from then on.
    """
    memories = MemoryStore(db)
    entry_id = memories.add('use uv, never pip, in this repository', scope='global')
    archive = MemoryArchiveStore(db)
    stale = archive.pending(10)                        # what the sweep read
    memories.update_content(entry_id, 'use hatch, never pip, in this repository')
    monkeypatch.setattr(archive, 'pending', lambda limit=10: stale)
    compactor = MemoryCompactor(db, archive=archive)

    out = compactor.sweep_memory_rows(batch=10)

    assert out == {'memory_archived': 0, 'memory_lost_races': 1}
    assert archive.search('pip') == []                 # the staged row rolled back
    monkeypatch.undo()
    retry = MemoryCompactor(db).sweep_memory_rows(batch=10)
    assert retry['memory_archived'] == 1
    entry = archive.open(archive.search('pip')[0]['id'])
    assert entry['original'] == 'use hatch, never pip, in this repository'


def test_a_blank_memory_row_does_not_stall_the_backlog(db):
    """A row with no content cannot be archived - and must not block the rest."""
    memories = MemoryStore(db)
    memories.add('   ', scope='global')                # newest, unarchivable
    memories.add('use uv, never pip, in this repository', scope='global')

    out = MemoryCompactor(db).sweep_memory_rows(batch=10)

    assert out['memory_archived'] == 1
    assert MemoryArchiveStore(db).search('pip')


def test_the_memory_row_is_untouched_and_a_rerun_is_idempotent(db):
    memories = MemoryStore(db)
    memories.add('use uv, never pip, in this repository', scope='global')

    compactor = MemoryCompactor(db)
    compactor.sweep_memory_rows(batch=10)
    again = compactor.sweep_memory_rows(batch=10)

    assert again['memory_archived'] == 0
    assert len(MemoryArchiveStore(db).search('uv')) == 1
    assert memories.retrieve(None, query='uv', kind='fact')       # still live
