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


def test_search_matches_a_word_only_the_original_carries(db):
    """#475: the index covers the original, so a rare word inside it finds the
    row even when neither header field carries that word."""
    store = MemoryArchiveStore(db)
    hit = store.add(
        source='history', kind='thinking', subject='exit code: 0',
        digest='exit code: 0',
        original='the prefill took 177s at 720 tok/s on 127k tokens',
        source_ref='history:s1#1:0', session_id='s1',
    )
    coinage = store.add(
        source='history', kind='thinking', subject='exit code: 0',
        digest='exit code: 0', original='all quiet here',
        source_ref='history:s1#2:0', session_id='s1',
    )

    hits = store.search('prefill')

    assert [h['id'] for h in hits] == [hit]
    assert hits[0]['id'] != coinage
    assert 'original' not in hits[0]      # still digests only


def test_an_index_at_the_old_two_column_shape_is_widened_on_connect(home):
    """#475: an archive created under #476 has an index over (subject, digest)
    and triggers for that shape. `CREATE ... IF NOT EXISTS` would never alter
    either, so the migration rebuilds the index and its triggers instead."""
    db = Database.connect(home)
    store = MemoryArchiveStore(db)
    old = store.add(
        source='history', kind='thinking', subject='compaction budget',
        digest='compaction budget notes',
        original='the prefill took 177s at 720 tok/s',
        source_ref='history:s1#1:0', session_id='s1',
    )
    conn = db._conn
    conn.execute('DROP TRIGGER memory_archive_fts_ai')
    conn.execute('DROP TRIGGER memory_archive_fts_ad')
    conn.execute('DROP TRIGGER memory_archive_fts_au')
    conn.execute('DROP TABLE memory_archive_fts')
    conn.execute(
        'CREATE VIRTUAL TABLE memory_archive_fts USING fts5('
        " subject, digest, content='memory_archive', content_rowid='id')"
    )
    conn.execute(
        "INSERT INTO memory_archive_fts(memory_archive_fts) VALUES ('rebuild')"
    )
    conn.execute(
        'CREATE TRIGGER memory_archive_fts_ai AFTER INSERT ON memory_archive'
        ' BEGIN INSERT INTO memory_archive_fts(rowid, subject, digest)'
        ' VALUES (new.id, new.subject, new.digest); END'
    )
    conn.commit()
    assert store.search('prefill') == []          # old shape cannot see it

    fresh = MemoryArchiveStore(Database.connect(home))
    assert [h['id'] for h in fresh.search('prefill')] == [old]

    # the triggers were recreated for the new shape, not left at the old one
    new = fresh.add(
        source='history', kind='thinking', subject='exit code: 0',
        digest='exit code: 0', original='tokens per second dropped steadily',
        source_ref='history:s1#2:0', session_id='s1',
    )
    assert [h['id'] for h in fresh.search('steadily')] == [new]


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


# --- what a digest kept (issue 338, rule 4) ---------------------------------


def _entry(store, original, digest, ref, **kw):
    return store.add(source='memory', kind='fact', subject='budget', digest=digest,
                     original=original, source_ref=ref, **kw)


def test_an_entry_says_how_much_of_the_original_its_digest_keeps(db):
    store = MemoryArchiveStore(db)
    entry = store.open(_entry(store, 'budget ' * 400, 'budget ... budget', 'memory:1',
                              tokens_before=700, tokens_after=70))
    assert entry['lossy'] is True
    assert entry['compaction_ratio'] == 0.1


def test_a_digest_that_only_folds_whitespace_is_lossless(db):
    store = MemoryArchiveStore(db)
    entry = store.open(_entry(store, 'budget\n  is 24k\n', 'budget is 24k', 'memory:2'))
    assert entry['lossy'] is False
    assert entry['compaction_ratio'] is None, 'nobody measured it'


def test_a_search_hit_carries_both(db):
    store = MemoryArchiveStore(db)
    _entry(store, 'budget is 24k', 'budget', 'memory:3', tokens_before=4, tokens_after=2)
    (hit,) = store.search('budget')
    assert (hit['lossy'], hit['compaction_ratio']) == (True, 0.5)


def test_recall_says_which_digests_are_cut(db):
    from codingdude.memory_archive import build_archive_toolset

    store = MemoryArchiveStore(db)
    _entry(store, 'budget is 24k', 'budget is 24k', 'memory:4')
    _entry(store, 'budget ' * 400, 'budget ... budget', 'memory:5',
           tokens_before=700, tokens_after=70)
    lines = build_archive_toolset(store).tools['recall'].function('budget').splitlines()
    cut = [line for line in lines if '(cut to 10%)' in line]
    assert len(cut) == 1 and 'budget ... budget' in cut[0]
