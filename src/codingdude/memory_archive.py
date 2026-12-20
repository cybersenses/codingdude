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
"""Memory archive (R107): the durable store of compacted memories.

Two representations per entry: the human-readable `original` (immutable,
never deleted) and a maximally compressed machine-readable `digest`. The
store has **no delete method** by design - retention is an invariant of the
type, not a convention (ADR #206). Retrieval is on demand (ADR #205):
`search` returns digests, `open` is the only way back to the original.

`source_ref` is the provenance link to the row this entry was compacted
from and is what makes a second compaction pass idempotent: `memory:<id>`
for a `memory` table row, `history:<session_id>#<seq>:<part index>` for a
conversation history part. The history form goes stale when
`replace_messages` renumbers `seq` - that is fine, the live reference is the
archive id the stub carries, `source_ref` is bookkeeping only.
"""

from .db import utc_now_iso as _now

_SOURCES = ('history', 'memory')


class MemoryArchiveStore:
    """SQLite-backed archive of compacted memories (R107)."""

    def __init__(self, db):
        """`db` is the shared Database; the archive lives beside `memory`."""
        self._db = db

    def add(self, source: str, kind: str, subject: str, digest: str,
            original: str, source_ref: str, *, session_id: str | None = None,
            workdir: str | None = None, tokens_before: int | None = None,
            tokens_after: int | None = None) -> int:
        """Write one archived memory - both tiers, in one statement.

        A repeated `(source, source_ref)` raises `sqlite3.IntegrityError`:
        a source is archived once, which is what makes a compaction sweep
        idempotent.
        """
        if source not in _SOURCES:
            raise ValueError(f"source must be one of {_SOURCES}, got {source!r}")
        if not original.strip():
            raise ValueError('original is required')
        if not source_ref.strip():
            raise ValueError('source_ref is required')
        now = _now()
        cur = self._db._conn.execute(
            'INSERT INTO memory_archive (source, source_ref, session_id, workdir,'
            ' kind, subject, digest, original, tokens_before, tokens_after,'
            ' created_at, compacted_at)'
            ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (source, source_ref, session_id, workdir, kind, subject.strip(),
             digest.strip(), original, tokens_before, tokens_after, now, now),
        )
        self._db._conn.commit()
        return cur.lastrowid

    def search(self, query: str, kind: str | None = None,
               workdir: str | None = None, limit: int = 10) -> list[dict]:
        """Entries whose subject or digest matches `query`, newest first.

        Scope follows `MemoryStore.retrieve`: `workdir=None` searches every
        project, a workdir searches global entries (`workdir IS NULL`) plus
        its own, so one project's archive cannot leak into another.

        Returns the machine-readable tier only; `original` is deliberately
        absent - `open` is the one way back to it.
        """
        rows = self._db._conn.execute(
            'SELECT id, source, kind, subject, digest, workdir, created_at'
            ' FROM memory_archive ORDER BY created_at DESC, id DESC'
        ).fetchall()
        if kind is not None:
            rows = [r for r in rows if r['kind'] == kind]
        if workdir is not None:
            rows = [r for r in rows if r['workdir'] in (None, workdir)]
        terms = [t.lower() for t in query.split() if len(t) > 2]
        if not terms and query.strip():
            # All tokens were short ('uv pip') - match the raw query so a
            # lookup does not falsely report no matches (same rule as
            # MemoryStore.retrieve).
            terms = [query.strip().lower()]

        def score(row) -> tuple[int, str]:
            hay = f"{row['subject']} {row['digest']}".lower()
            hits = sum(1 for t in terms if t in hay)
            return (hits, row['created_at'])

        ranked = sorted(rows, key=score, reverse=True)
        if terms:
            ranked = [r for r in ranked if score(r)[0] > 0]
        return [dict(r) for r in ranked[:limit]]

    def open(self, archive_id: int) -> dict | None:
        """The full entry, `original` included - the only path to the
        human-readable tier."""
        row = self._db._conn.execute(
            'SELECT * FROM memory_archive WHERE id = ?', (archive_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def pending(self, limit: int = 50) -> list[dict]:
        """The memory-source backlog: newest-first `memory` rows that have no
        archive entry yet. The history source is scanned by its compactor,
        which must parse message payloads and lives in the run path (R107-2).
        """
        rows = self._db._conn.execute(
            'SELECT m.id, m.scope, m.workdir, m.content, m.kind, m.created_at'
            ' FROM memory m'
            ' WHERE NOT EXISTS (SELECT 1 FROM memory_archive a'
            "                   WHERE a.source = 'memory'"
            "                     AND a.source_ref = 'memory:' || m.id)"
            ' ORDER BY m.created_at DESC, m.id DESC LIMIT ?',
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
