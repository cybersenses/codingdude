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
"""Memory archive (R107): two-tier records and the no-delete invariant."""

import sqlite3

import pytest

from codingdude.db import Database
from codingdude.memory import MemoryStore
from codingdude.memory_archive import MemoryArchiveStore

_ORIGINAL = 'the long rambling thought about context budgets, 127k tokens'


def test_open_returns_the_original_and_the_subject(db):
    store = MemoryArchiveStore(db)
    archive_id = store.add(
        source='history', kind='thinking', subject='context budget',
        digest='ctx budget 24k; reserve instructions',
        original=_ORIGINAL, source_ref='history:s1#3:0', session_id='s1',
    )
    entry = store.open(archive_id)
    assert entry['original'] == _ORIGINAL
    assert entry['subject'] == 'context budget'
    assert entry['digest'] == 'ctx budget 24k; reserve instructions'


def test_search_returns_digests_never_the_original(db):
    store = MemoryArchiveStore(db)
    store.add(
        source='history', kind='thinking', subject='context budget',
        digest='ctx budget 24k; reserve instructions',
        original=_ORIGINAL, source_ref='history:s1#3:0', session_id='s1',
    )
    hits = store.search('budget')
    assert len(hits) == 1
    assert hits[0]['digest'] == 'ctx budget 24k; reserve instructions'
    assert 'original' not in hits[0]


def test_source_must_be_history_or_memory(db):
    store = MemoryArchiveStore(db)
    with pytest.raises(ValueError):
        store.add(source='note', kind='thinking', subject='x', digest='d',
                  original='o', source_ref='note:1')


def test_search_ranks_by_hit_count_then_recency(db):
    store = MemoryArchiveStore(db)
    weaker = store.add(
        source='history', kind='text', subject='budget', digest='budget notes',
        original='o1', source_ref='history:s1#1:0', session_id='s1',
    )
    stronger = store.add(
        source='history', kind='text', subject='budget window',
        digest='context budget window', original='o2',
        source_ref='history:s1#2:0', session_id='s1',
    )
    hits = store.search('context budget window')
    assert [hit['id'] for hit in hits] == [stronger, weaker]


def test_search_matches_a_word_prefix_through_the_index(db):
    """#476: the index matches a word from its start, the way substring
    matching used to cover a plural ('budget' -> 'budgets')."""
    store = MemoryArchiveStore(db)
    hit = store.add(
        source='history', kind='thinking', subject='compaction budgets',
        digest='compaction notes', original=_ORIGINAL,
        source_ref='history:s1#1:0', session_id='s1',
    )
    assert [h['id'] for h in store.search('budget')] == [hit]


def test_search_survives_fts_syntax_in_the_query(db):
    store = MemoryArchiveStore(db)
    hit = store.add(
        source='history', kind='thinking', subject='budget tight',
        digest='budget notes', original=_ORIGINAL,
        source_ref='history:s1#1:0', session_id='s1',
    )
    assert [h['id'] for h in store.search('budget tight')] == [hit]
    assert store.search('" - ( )') == []


def test_rows_archived_before_the_index_existed_are_indexed(home):
    """#476: the migration derives the index from the rows already archived."""
    db = Database.connect(home)
    hit = MemoryArchiveStore(db).add(
        source='history', kind='thinking', subject='compaction budget',
        digest='compaction budget notes', original=_ORIGINAL,
        source_ref='history:s1#1:0', session_id='s1',
    )
    db._conn.execute('DROP TABLE memory_archive_fts')
    db._conn.commit()
    fresh = Database.connect(home)
    assert [h['id'] for h in MemoryArchiveStore(fresh).search('compaction')] == [hit]


def test_the_schema_refuses_a_third_source(home):
    Database.connect(home)  # creates the file and applies _SCHEMA
    conn = sqlite3.connect(home / 'codingdude.db')
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                'INSERT INTO memory_archive (source, source_ref, kind, subject,'
                ' digest, original, created_at, compacted_at)'
                " VALUES ('note', 'n:1', 'thinking', 'x', 'd', 'o', 'now', 'now')"
            )
    finally:
        conn.close()


def test_the_original_is_immutable_there_is_no_delete_path(db):
    store = MemoryArchiveStore(db)
    archive_id = store.add(
        source='history', kind='thinking', subject='context budget',
        digest='ctx budget 24k', original=_ORIGINAL,
        source_ref='history:s1#3:0', session_id='s1',
    )
    assert not [name for name in dir(store) if name.startswith('delete')]
    assert not [name for name in dir(store) if name.startswith('update')]
    assert store.open(archive_id)['original'] == _ORIGINAL


def test_a_source_ref_is_archived_once(db):
    store = MemoryArchiveStore(db)
    store.add(source='memory', kind='fact', subject='uv', digest='use uv',
              original='use uv, never pip', source_ref='memory:1')
    with pytest.raises(sqlite3.IntegrityError):
        store.add(source='memory', kind='fact', subject='uv', digest='use uv',
                  original='use uv, never pip', source_ref='memory:1')


def test_deleting_the_session_keeps_the_archived_original(db):
    store = MemoryArchiveStore(db)
    archive_id = store.add(
        source='history', kind='thinking', subject='context budget',
        digest='ctx budget 24k', original=_ORIGINAL,
        source_ref='history:s1#3:0', session_id='s1', workdir='C:/proj',
    )
    db.delete_session('s1')
    assert store.open(archive_id)['original'] == _ORIGINAL


def test_search_is_scoped_to_the_workdir(db):
    store = MemoryArchiveStore(db)
    mine = store.add(
        source='history', kind='text', subject='budget', digest='budget notes',
        original='o-mine', source_ref='history:s1#1:0', workdir='C:/proj',
    )
    shared = store.add(
        source='history', kind='text', subject='budget', digest='budget notes',
        original='o-shared', source_ref='history:s2#1:0',
    )
    other = store.add(
        source='history', kind='text', subject='budget', digest='budget notes',
        original='o-other', source_ref='history:s3#1:0', workdir='C:/other',
    )
    assert {hit['id'] for hit in store.search('budget', workdir='C:/proj')} == {
        mine, shared,
    }
    assert {hit['id'] for hit in store.search('budget')} == {mine, shared, other}
    assert all('workdir' in hit for hit in store.search('budget'))


def test_pending_is_the_memory_rows_without_an_archive_entry(db):
    memories = MemoryStore(db)
    older = memories.add('older fact about pip', scope='global')
    newer = memories.add('newer fact about uv', scope='global')
    store = MemoryArchiveStore(db)
    store.add(source='memory', kind='fact', subject='pip', digest='pip fact',
              original='older fact about pip', source_ref=f'memory:{older}')

    pending = store.pending()
    assert [row['id'] for row in pending] == [newer]
