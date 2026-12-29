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
"""Memory compactor (R107): the background pass that archives old context.

Compaction is archival, not lossy (ADR #206). A part that leaves the live
conversation becomes two tiers in `memory_archive`: the `original`, kept
forever, and a machine-readable `digest` that is what searches match. The
live part is replaced by a stub carrying the archive id, so the thread from
the conversation to the original is never broken.

One seam, two sources (R107-3):
  * `history` - `thinking` first, then assistant `text` and `tool-return`,
    newest first, everything past the verbatim tail of a session;
  * `memory` - `memory` rows (fact / solution), newest first.

Nothing here is on the request path: the server's always-on loop calls
`sweep()` between turns (ADR #207), so a busy session pays context until the
sweep catches up and never pays latency.

The digest is deterministic and LLM-free - a sweep costs no tokens and is
testable. `memory_summary` later replaces it with one a local model wrote; the
contract (subject + digest, original retained) does not change.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path

from .context import CHARS_PER_TOKEN, head_tail
from .memory_archive import MemoryArchiveStore
from .messages import decode_messages, encode_messages

logger = logging.getLogger(__name__)

#: Conversation kinds the compactor may stub, in sweep-priority order.
#: `thinking` leads: measured 27k of a live session's 72k estimated tokens is
#: reasoning nobody reads again, and it is the most compressible region.
HISTORY_KINDS: tuple[str, ...] = ('thinking', 'text', 'tool-return')

#: Newest messages of a session kept verbatim. The tail is the turn the next
#: request carries anyway; stubbing it would cut the thread the model holds.
VERBATIM_MESSAGES = 10

#: Messages read per session per sweep (newest first, so the tail is what the
#: bound can ever exclude).
SCAN_MESSAGES = 200

#: Chars a digest keeps (head+tail through `context.head_tail`) - the
#: machine-readable tier: small enough to search cheaply, long enough to
#: recognise a hit and ask for the original.
DIGEST_CHARS = 400
#: Chars of the subject line kept as the entry's headline.
SUBJECT_CHARS = 80

#: Below this a part is not worth an archive row: the stub plus the id would
#: cost about as much as the text it replaced.
MIN_COMPACT_CHARS = 200

#: Leading marker of a stubbed part - what makes a second sweep a no-op.
STUB_PREFIX = '[archived #'


def archive_stub(archive_id: int, kind: str, chars: int) -> str:
    """The stub that replaces a compacted part (invariant 2, tech design #9).

    It carries the archive id, which is the one reference that survives
    `replace_messages` renumbering `seq`. ASCII only, like every other stub
    the context module writes.
    """
    return (f'{STUB_PREFIX}{archive_id}: {kind}, {chars} chars'
            f' - open_archive({archive_id})]')


def subject_of(text: str) -> str:
    """The entry's headline: its first non-empty line, collapsed and clipped."""
    for line in text.splitlines():
        collapsed = ' '.join(line.split())
        if collapsed:
            return collapsed[:SUBJECT_CHARS]
    return '(empty)'


def digest_of(text: str) -> str:
    """The machine-readable tier: one line, both ends kept, middle dropped."""
    return head_tail(' '.join(text.split()), DIGEST_CHARS)


def _estimate(text: str) -> int:
    """Token estimate for the archive's before/after columns."""
    return len(text) // CHARS_PER_TOKEN


def stub_part(part, text: str):
    """A copy of `part` carrying `text` (part kind preserved).

    A `thinking` part's `signature` / `provider_details` authenticate the text
    they were issued for, so they go with it: sending a signature over text it
    never signed is a provider error, not a saving.
    """
    clone = copy.copy(part)
    clone.content = text
    if getattr(part, 'part_kind', '') == 'thinking':
        clone.signature = None
        clone.provider_details = None
    return clone


class MemoryCompactor:
    """The compaction policy over both sources (R107-2 / R107-3)."""

    def __init__(self, db, archive: MemoryArchiveStore | None = None,
                 home: Path | None = None):
        """`home` is the config home: when given, each archived history part
        also appends a MEMORY_ARCHIVED line to that session's trace."""
        self._db = db
        self._archive = archive or MemoryArchiveStore(db)
        self._home = home

    def sweep(self, *, batch: int = 20, verbatim: int = VERBATIM_MESSAGES,
              sessions: int = 20) -> dict[str, int]:
        """One bounded pass over both sources. Returns what it archived."""
        history = self.sweep_history(batch=batch, verbatim=verbatim,
                                     sessions=sessions)
        memory = self.sweep_memory_rows(batch=batch)
        return {**history, **memory}

    def sweep_history(self, *, batch: int = 20, verbatim: int = VERBATIM_MESSAGES,
                      sessions: int = 20) -> dict[str, int]:
        """Archive at most `batch` history parts, newest session first.

        Order is the design's: the newest conversation is compacted first and
        the sweep works backwards, so the context the next turn is about to
        carry is the first to shrink. A session with a run in flight is
        skipped - its worker owns that history - and a lost compare-and-set
        (the worker rewrote the payload underneath us) is counted and left for
        the next sweep.
        """
        archived = 0
        lost = 0
        for session_id, workdir in self._idle_sessions(sessions):
            if archived >= batch:
                break
            for position, seq, payload in self._newest_messages(session_id):
                if archived >= batch:
                    break
                if position < verbatim:
                    continue
                done, raced = self.compact_message(
                    session_id, workdir, seq, payload, batch - archived,
                )
                archived += done
                lost += 1 if raced else 0
        return {'archived': archived, 'lost_races': lost}

    def sweep_memory_rows(self, *, batch: int = 20) -> dict[str, int]:
        """Archive the newest `memory` rows that have no archive entry yet.

        Same compare-and-set rule as the history source (R107-2): the archive
        insert is staged, then the source row is asserted to still hold the
        content that was read. A row rewritten underneath the sweep (a
        `record_solution` refinement, an `update_content`) fails the assert,
        the staged row is rolled back with it, and the fresh content is picked
        up on the next sweep - which is what `pending()`'s NOT EXISTS would
        otherwise deny, having already excluded the id.
        """
        archived = 0
        lost = 0
        for row in self._archive.pending(batch):
            content = row['content']
            digest = digest_of(content)
            self._archive.stage(
                'memory', row['kind'], subject_of(content), digest, content,
                f"memory:{row['id']}", workdir=row.get('workdir'),
                tokens_before=_estimate(content),
                tokens_after=_estimate(digest),
            )
            # The CAS: a no-op write whose WHERE clause asserts the row still
            # holds the content this sweep archived. It is an UPDATE, not a
            # SELECT, because a plain read would not begin the write
            # transaction that makes the assert atomic.
            cur = self._db._conn.execute(
                'UPDATE memory SET content = ? WHERE id = ? AND content = ?',
                (content, row['id'], content),
            )
            if cur.rowcount != 1:
                self._db._conn.rollback()
                logger.info('MEMORY_ARCHIVE_RACE source=memory id=%s', row['id'])
                lost += 1
                continue
            self._db._conn.commit()
            archived += 1
        if archived:
            logger.info('MEMORY_ARCHIVED source=memory rows=%s', archived)
        return {'memory_archived': archived, 'memory_lost_races': lost}

    def _idle_sessions(self, limit: int) -> list[tuple[str, str | None]]:
        """Sessions with no run in flight, most recently updated first."""
        rows = self._db._conn.execute(
            'SELECT s.session_id, s.workdir FROM sessions s'
            ' WHERE NOT EXISTS (SELECT 1 FROM runs r'
            '                   WHERE r.session_id = s.session_id'
            "                     AND r.status = 'running')"
            ' ORDER BY s.updated_at DESC LIMIT ?',
            (limit,),
        ).fetchall()
        return [(r['session_id'], r['workdir']) for r in rows]

    def _newest_messages(self, session_id: str) -> list[tuple[int, int, str]]:
        """(index from the newest, seq, payload) for one session, newest first."""
        rows = self._db._conn.execute(
            'SELECT seq, payload FROM messages WHERE session_id = ?'
            ' ORDER BY seq DESC LIMIT ?',
            (session_id, SCAN_MESSAGES),
        ).fetchall()
        return [(i, r['seq'], r['payload']) for i, r in enumerate(rows)]

    def compact_message(self, session_id: str, workdir: str | None, seq: int,
                        payload: str, budget: int) -> tuple[int, bool]:
        """Archive + stub this message's eligible parts in one transaction.

        Returns (parts archived, lost race?). The archive rows are staged, not
        committed: the stub is a compare-and-set on the payload that was read,
        so both writes land or neither does. Public because the CAS is a
        contract - a test has to be able to hand it a payload the row no
        longer holds, which is exactly the race it exists for.
        """
        messages = decode_messages([payload])
        if not messages:
            return 0, False
        message = messages[0]
        parts, entries = self._stage_parts(message, session_id, workdir, seq, budget)
        if not entries:
            return 0, False
        new_message = copy.copy(message)
        new_message.parts = parts
        cur = self._db._conn.execute(
            'UPDATE messages SET payload = ?'
            ' WHERE session_id = ? AND seq = ? AND payload = ?',
            (encode_messages([new_message]), session_id, seq, payload),
        )
        if cur.rowcount != 1:
            # The worker replaced the history between the read and the write:
            # roll the archive rows back with the stub and retry next sweep.
            self._db._conn.rollback()
            logger.info('MEMORY_ARCHIVE_RACE session=%s seq=%s', session_id, seq)
            return 0, True
        self._db._conn.commit()
        self._trace(session_id, seq, entries)
        return len(entries), False

    def _stage_parts(self, message, session_id: str, workdir: str | None,
                     seq: int, budget: int) -> tuple[list, list[dict]]:
        """Stage one archive row per eligible part; return (parts, entries)."""
        new_parts: list = []
        entries: list[dict] = []
        for index, part in enumerate(getattr(message, 'parts', [])):
            content = getattr(part, 'content', None)
            kind = getattr(part, 'part_kind', '')
            if (kind not in HISTORY_KINDS or not isinstance(content, str)
                    or len(entries) >= budget):
                new_parts.append(part)
                continue
            if content.startswith(STUB_PREFIX) or len(content) < MIN_COMPACT_CHARS:
                new_parts.append(part)
                continue
            source_ref = f'history:{session_id}#{seq}:{index}'
            archive_id = self._archive.archive_id_for('history', source_ref)
            if archive_id is None:
                digest = digest_of(content)
                archive_id = self._archive.stage(
                    'history', kind, subject_of(content), digest, content,
                    source_ref, session_id=session_id, workdir=workdir,
                    tokens_before=_estimate(content),
                    tokens_after=_estimate(digest),
                )
            new_parts.append(stub_part(
                part, archive_stub(archive_id, kind, len(content)),
            ))
            entries.append({'id': archive_id, 'kind': kind, 'chars': len(content)})
        return new_parts, entries

    def _trace(self, session_id: str, seq: int, entries: list[dict]) -> None:
        """Append one MEMORY_ARCHIVED line per part to the session's trace."""
        if not self._home:
            return
        from .traces import append_trace_line

        trace_file = Path(self._home) / 'traces' / f'{session_id}.jsonl'
        for entry in entries:
            append_trace_line(trace_file, {
                'type': 'MEMORY_ARCHIVED', 'source': 'history',
                'session_id': session_id, 'seq': seq, **entry,
            })
