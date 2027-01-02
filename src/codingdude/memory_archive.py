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

import re

from pydantic_ai.toolsets import FunctionToolset

from .db import utc_now_iso as _now
from .project_key import project_key

_SOURCES = ('history', 'memory')


def _with_fidelity(entry: dict) -> dict:
    """What the digest kept of the original (issue 338, rule 4).

    Derived from the row, so entries archived before this existed carry it too.
    `lossy` is about the digest alone: the original is always kept, and `open`
    returns it. Folding whitespace is not a loss. The ratio is None when the
    writer did not measure the tokens.
    """
    before, after = entry.get('tokens_before'), entry.get('tokens_after')
    return {
        **entry,
        'lossy': ' '.join(entry['original'].split()) != entry['digest'],
        'compaction_ratio': (round(after / before, 3)
                             if before and after is not None else None),
    }


class MemoryArchiveStore:
    """SQLite-backed archive of compacted memories (R107)."""

    def __init__(self, db):
        """`db` is the shared Database; the archive lives beside `memory`."""
        self._db = db

    def add(self, source: str, kind: str, subject: str, digest: str,
            original: str, source_ref: str, *, session_id: str | None = None,
            workdir: str | None = None, tokens_before: int | None = None,
            tokens_after: int | None = None) -> int:
        """Write one archived memory - both tiers, in one statement, and commit.

        A repeated `(source, source_ref)` raises `sqlite3.IntegrityError`:
        a source is archived once, which is what makes a compaction sweep
        idempotent.
        """
        archive_id = self.stage(
            source, kind, subject, digest, original, source_ref,
            session_id=session_id, workdir=workdir,
            tokens_before=tokens_before, tokens_after=tokens_after,
        )
        self._db._conn.commit()
        return archive_id

    def stage(self, source: str, kind: str, subject: str, digest: str,
              original: str, source_ref: str, *, session_id: str | None = None,
              workdir: str | None = None, tokens_before: int | None = None,
              tokens_after: int | None = None) -> int:
        """The same write WITHOUT committing - the caller owns the transaction.

        R107-2: a history compaction writes the archive row and stubs the live
        part together, and the stub is a compare-and-set on the payload it
        read. Both statements must land or neither, so the archive insert
        cannot commit on its own; a lost race rolls the row back.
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
        return cur.lastrowid

    def archive_id_for(self, source: str, source_ref: str) -> int | None:
        """The archive id already holding this source, or None.

        A part that was archived once and then re-persisted verbatim (a worker
        writing its in-memory history back over a compaction) is still
        archived: the sweep re-stubs it with this id instead of inserting a
        second row.
        """
        row = self._db._conn.execute(
            'SELECT id FROM memory_archive WHERE source = ? AND source_ref = ?',
            (source, source_ref),
        ).fetchone()
        return row['id'] if row is not None else None

    def search(self, query: str, kind: str | None = None,
               workdir: str | None = None, limit: int = 10) -> list[dict]:
        """Entries whose subject, digest or original matches `query`, newest
        first.

        Candidates come from the FTS index over (subject, digest, original)
        (#476, #475), so a query costs an index lookup instead of a scan of
        the whole archive. A term matches as a word prefix there, while the
        ranking below still counts the query terms literally present, so the
        order of results is the one this method has always returned.

        Scope follows `MemoryStore.retrieve`: `workdir=None` searches every
        project, a workdir searches global entries (`workdir IS NULL`) plus
        its own, so one project's archive cannot leak into another.

        Returns the machine-readable tier only; `original` is read here to
        rank and to let a rare word inside it find the row (#475), and is
        dropped from every hit - `open` is the one way back to it.
        """
        terms = [t.lower() for t in query.split() if len(t) > 2]
        if not terms and query.strip():
            # All tokens were short ('uv pip') - match the raw query so a
            # lookup does not falsely report no matches (same rule as
            # MemoryStore.retrieve).
            terms = [query.strip().lower()]

        rows = self._candidates(terms) if terms else self._newest()
        if kind is not None:
            rows = [r for r in rows if r['kind'] == kind]
        if workdir is not None:
            rows = [r for r in rows if r['workdir'] in (None, project_key(workdir))]

        def score(row) -> tuple[int, str]:
            hay = (
                f"{row['subject']} {row['digest']} {row['original']}"
            ).lower()
            hits = sum(1 for t in terms if t in hay)
            return (hits, row['created_at'])

        ranked = sorted(rows, key=score, reverse=True)
        if terms:
            ranked = [r for r in ranked if score(r)[0] > 0]
        hits = []
        for row in ranked[:limit]:
            hit = _with_fidelity(dict(row))
            hit.pop('original', None)
            hits.append(hit)
        return hits

    def _newest(self) -> list:
        """The whole archive, newest first - what an empty query returns."""
        return self._db._conn.execute(
            'SELECT id, source, kind, subject, digest, original, workdir,'
            ' tokens_before, tokens_after, digest_by, created_at'
            ' FROM memory_archive ORDER BY created_at DESC, id DESC'
        ).fetchall()

    def _candidates(self, terms: list[str]) -> list:
        """The rows the FTS index matches for `terms`, newest first.

        A term is split into its words before it enters the query: the MATCH
        expression is FTS5 syntax and a query is free text, so its punctuation
        (`"`, `-`, `*`, `/`, `.`) must not reach it as syntax - and deleting
        those characters instead of splitting on them would glue `pre-push`
        into `prepush`, which no token begins with.
        """
        words = [word for term in terms for word in re.split(r'\W+', term)
                 if word]
        match = ' OR '.join(f'"{word}"*' for word in words)
        if not match:
            return []
        return self._db._conn.execute(
            'SELECT id, source, kind, subject, digest, original, workdir,'
            ' tokens_before, tokens_after, digest_by, created_at'
            ' FROM memory_archive'
            ' WHERE id IN (SELECT rowid FROM memory_archive_fts'
            '               WHERE memory_archive_fts MATCH ?)'
            ' ORDER BY created_at DESC, id DESC',
            (match,),
        ).fetchall()

    def open(self, archive_id: int) -> dict | None:
        """The full entry, `original` included - the only path to the
        human-readable tier."""
        row = self._db._conn.execute(
            'SELECT * FROM memory_archive WHERE id = ?', (archive_id,)
        ).fetchone()
        return _with_fidelity(dict(row)) if row is not None else None

    def without_summary(self, kinds: tuple[str, ...], min_chars: int,
                        limit: int) -> list[dict]:
        """The newest entries whose digest no model has written or declined."""
        return [dict(r) for r in self._db._conn.execute(
            'SELECT id, kind, original FROM memory_archive'
            f" WHERE digest_by IS NULL AND kind IN ({','.join('?' * len(kinds))})"
            '   AND length(original) >= ? ORDER BY id DESC LIMIT ?',
            (*kinds, min_chars, limit)).fetchall()]

    def replace_digest(self, archive_id: int, subject: str, digest: str,
                       *, by: str) -> None:
        """A better digest for the same memory. The original has no such method."""
        from .context import CHARS_PER_TOKEN

        self._db._conn.execute(
            'UPDATE memory_archive SET subject = ?, digest = ?, digest_by = ?,'
            ' tokens_after = ? WHERE id = ?',
            (subject[:80], digest, by, len(digest) // CHARS_PER_TOKEN, archive_id))
        self._db._conn.commit()

    def set_digest_by(self, archive_id: int, by: str) -> None:
        self._db._conn.execute(
            'UPDATE memory_archive SET digest_by = ? WHERE id = ?', (by, archive_id))
        self._db._conn.commit()

    def pending(self, limit: int = 50) -> list[dict]:
        """The memory-source backlog: newest-first `memory` rows that have no
        archive entry yet. The history source is scanned by its compactor
        (`memory_compactor.MemoryCompactor.sweep_history`), which must parse
        message payloads; both run from the server's always-on loop (R107-2,
        R107-3), never in a run.

        A row with no content is not a memory and cannot be archived, so it is
        excluded here rather than in the sweeper: `stage` would refuse it, and
        a refusal among the newest rows would stall the backlog behind it.
        """
        rows = self._db._conn.execute(
            'SELECT m.id, m.scope, m.workdir, m.content, m.kind, m.created_at'
            ' FROM memory m'
            ' WHERE TRIM(m.content) <> \'\''
            '   AND NOT EXISTS (SELECT 1 FROM memory_archive a'
            "                   WHERE a.source = 'memory'"
            "                     AND a.source_ref = 'memory:' || m.id)"
            ' ORDER BY m.created_at DESC, m.id DESC LIMIT ?',
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


#: Most hits one `recall` call may return: the digest tier is small, but an
#: unbounded result set is the index problem in a different costume (ADR #205).
RECALL_LIMIT_MAX = 25


def build_archive_toolset(archive: MemoryArchiveStore,
                          workdir: str | None = None) -> FunctionToolset:
    """`recall` / `open_archive` - the agent's way back to a compacted memory.

    Retrieval is on demand (ADR #205): nothing from the archive is injected at
    session start, because an injected index grows with the archive and the
    prompt cost would grow with it. A constant-size skill says the archive
    exists; these two tools are the search, and what they return is the
    injection.
    """

    def _cut(hit: dict) -> str:
        if not hit['lossy']:
            return ''
        if hit.get('digest_by') not in (None, 'plain'):
            return ' (summary)'
        ratio = hit['compaction_ratio']
        return ' (cut)' if ratio is None else f' (cut to {ratio:.0%})'

    def recall(query: str, kind: str | None = None, limit: int = 10) -> str:
        """Search the memory archive for memories compacted out of the conversation.

        Returns the machine-readable digests with their archive ids; call
        open_archive(id) for the original text. `kind` narrows the search to
        thinking, text, tool-return, fact or solution.
        """
        cap = max(1, min(int(limit), RECALL_LIMIT_MAX))
        hits = archive.search(query, kind=kind, workdir=workdir, limit=cap)
        if not hits:
            return f'no archived memory matches {query!r}'
        lines = [
            f"- #{h['id']} [{h['kind']}] {h['subject']} | {h['digest']}{_cut(h)}"
            for h in hits
        ]
        return ('archived memories (digests - open_archive(id) for the original):\n'
                + '\n'.join(lines))

    def open_archive(id: int) -> str:
        """The original text of one archived memory, by its archive id."""
        entry = archive.open(int(id))
        if entry is None:
            return f'no archive entry #{id}'
        return (f"#{entry['id']} [{entry['kind']}] {entry['subject']}"
                f" (archived {entry['compacted_at']})\n{entry['original']}")

    return FunctionToolset([recall, open_archive])
