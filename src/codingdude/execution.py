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
"""R9: crash-safe execution claims on tickets.

A ticket claim is an *attempt*: it records who claimed the ticket, the plan,
per-step progress with verification evidence, and a heartbeat. A fresh session
resumes by reading the latest attempt instead of re-deriving state from git.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic_ai import FunctionToolset

from .db import utc_now_iso as _now
from .project_key import project_key
from .roadmap import RoadmapStore


def _iso(dt: datetime) -> str:
    return dt.isoformat()


class EvidenceError(Exception):
    """The evidence gate (DE-1, decision #95): a 'done' step lacks the
    structured evidence required to verify it, or a 'done' release is
    blocked by drift. The only bypass is a recorded waiver."""


def _validated_evidence(
    index: int,
    command: str | None,
    exit_code: int | None,
    key_output_line: str | None,
) -> dict:
    """Structured evidence for a 'done' step. Free text is not accepted:
    narrative assertion is the unverifiable class this gate closes."""
    command = command.strip() if isinstance(command, str) else ''
    key_line = key_output_line.strip() if isinstance(key_output_line, str) else ''
    missing = []
    if not command:
        missing.append('command')
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        missing.append('exit_code')
    if not key_line:
        missing.append('key_output_line')
    if missing:
        raise EvidenceError(
            f'step {index} marked done without complete evidence — missing or'
            f' invalid: {", ".join(missing)}. Evidence is structured, not free'
            ' text: command = the verification command you ran, exit_code ='
            ' its exit code, key_output_line = the output line that proves it'
            ' (e.g. "3 passed"). Run the check, then record it.'
        )
    return {
        'command': command,
        'exit_code': exit_code,
        'key_output_line': key_line,
    }


def _drift_flags(steps: list[dict]) -> dict:
    """Drift signals for one attempt's steps — the single source both
    drift() (audit view) and release() (write-time gate) read. Legacy
    free-text evidence strings are demoted to 'unverified', honestly."""
    without_evidence: list[int] = []
    unverified: list[int] = []
    out_of_order: list[int] = []
    seen_todo = False
    for i, step in enumerate(steps):
        if step['status'] != 'done':
            seen_todo = True
            continue
        evidence = step.get('evidence')
        if evidence is None:
            without_evidence.append(i)
        elif isinstance(evidence, str):
            unverified.append(i)
        if seen_todo:
            out_of_order.append(i)
    return {
        'done_without_evidence': without_evidence,
        'unverified_evidence': unverified,
        'out_of_order': out_of_order,
    }


#: Attempt-level evaluator budget (DE-2, decision #96): the release pass,
#: fix loops, and milestone passes share it; exhaustion stops the loop and
#: surfaces NEEDS_OPERATOR — the convergence alarm against runaway cost.
EVALUATOR_CAP = 3

#: The user closed the ticket without a PASS.
OVERRIDDEN = 'OVERRIDDEN'
#: The evaluator ran and never said anything usable, or failed.
NO_VERDICT = 'NO_VERDICT'


def _git(workdir: str, *args: str, env: dict | None = None) -> str | None:
    try:
        out = subprocess.run(
            ['git', *args], cwd=workdir, capture_output=True, text=True,
            timeout=60, env={**os.environ, **env} if env else None)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def _head(workdir: str) -> str | None:
    return _git(workdir, 'rev-parse', '--verify', 'HEAD')


def content_tree(workdir: str) -> str | None:
    """What the files say, as git's own tree id; None without git.

    The same before and after a commit, so committing graded work does not make
    its PASS stale. Written through a copy of the index: the user's is not touched.
    """
    index = _git(workdir, 'rev-parse', '--git-path', 'index')
    if index is None:
        return None
    with tempfile.TemporaryDirectory(prefix='codingdude-tree-') as tmp:
        copy = Path(tmp) / 'index'
        try:
            # copy2 keeps the index's mtime: git only re-hashes a racy entry
            # (entry mtime >= index file mtime), so a copy stamped with the
            # current time trusts the stale stat cache and misses a same-size edit
            shutil.copy2(Path(workdir) / index, copy)
        except OSError:
            pass  # a repository without an index yet: git makes one
        env = {'GIT_INDEX_FILE': str(copy)}
        if _git(workdir, 'add', '--all', '.', env=env) is None:
            return None
        return _git(workdir, 'write-tree', env=env)


async def ask_to_close(approvals, ticket_id: int, why: str) -> bool:
    """Ask the person, and only a person, to close a ticket without a PASS.

    No switch answers for them: not `--yolo`, not a long-run mode, not an
    approved pattern. Nobody to ask means no.
    """
    if approvals is None or getattr(approvals, 'ask', None) is None \
            or getattr(approvals, 'mode', None) == 'unattended':
        return False
    return await approvals.ask(
        f'CLOSE TICKET #{ticket_id} WITHOUT A PASS - {why}'
    ) in ('approve', 'pattern')


#: The trigger of a fan-out's own grade (R111 DE-8). It is kept on the attempt as
#: history, and is neither the ticket's PASS nor one of its capped passes: it
#: graded a diff, not the ticket's contract.
CONSOLIDATION_TRIGGER = 'consolidation'

#: Plan-step marker syntax (DE-2 #296, pinned by test): leading [tag] groups
#: on a plan step — [milestone] flags a boundary evaluation; [function:name]
#: carries the DE-7 function tag (#299 consumes it). Recognized only at the
#: start of the text; the text itself is kept verbatim.
_TAG_RE = re.compile(r'^(?:\[(milestone|function:[A-Za-z][\w-]*)\]\s*)+')
_TAG_ONLY_RE = re.compile(r'^\[(milestone|function:[A-Za-z][\w-]*)\]\s*')


def _parse_step_tags(text: str) -> dict:
    """Marker flags for one plan-step text: {'milestone': True} and/or
    {'function': name}; {} for an untagged step (byte-compat default)."""
    tags: dict = {}
    rest = text
    while True:
        m = _TAG_ONLY_RE.match(rest)
        if m is None:
            break
        name = m.group(1)
        if name == 'milestone':
            tags['milestone'] = True
        else:
            tags['function'] = name.removeprefix('function:')
        rest = rest[m.end():]
    return tags


class ExecutionStore:
    """Attempt lineage for tickets, scoped by workdir."""

    def __init__(self, db, workdir: str, stale_after_s: int = 900):
        self.db = db
        self.workdir = workdir  # where the files are
        self.project = project_key(workdir)  # whose rows they are (#504)
        self.stale_after_s = stale_after_s

    def claim(
        self,
        ticket_id: int,
        session_id: str,
        plan_steps: list[str] | None = None,
    ) -> dict:
        """Claim a ticket. Crash-safe: an attempt held by another session
        whose run is verifiably dead (terminal runs row) is taken over
        immediately — inheriting its plan, steps, evidence, and waivers —
        one held by a session with no terminal run only yields to heartbeat
        staleness (marked 'stale', no inheritance); a fresh one blocks.
        Same-session claims reuse their attempt."""
        live = self.db._conn.execute(
            "SELECT * FROM ticket_execution"
            " WHERE ticket_id = ? AND workdir = ? AND status = 'claimed'"
            ' ORDER BY id DESC LIMIT 1',
            (ticket_id, self.project),
        ).fetchone()
        if live is not None and live['session_id'] != session_id:
            run_status = self._newest_run_status(live['session_id'])
            if run_status is not None and run_status != 'running':
                # DE-4: death-verified takeover — the runs-table join is the
                # only trigger (never heartbeat staleness alone, which can
                # misread a live session under load).
                return self._take_over(live, session_id)
            if run_status is not None:
                # The holder's run is still 'running': live, whatever the
                # heartbeat says (a busy tool call can lag it). The reaper
                # and boot reconcile turn a dead run terminal within seconds,
                # so takeover never waits on staleness in practice.
                raise ValueError(
                    f'ticket #{ticket_id} already claimed by session'
                    f" {live['session_id']} (run still {run_status})"
                )
            cutoff = _iso(datetime.now(UTC) - timedelta(seconds=self.stale_after_s))
            if live['heartbeat_at'] <= cutoff:
                self.db._conn.execute(
                    "UPDATE ticket_execution SET status = 'stale' WHERE id = ?",
                    (live['id'],),
                )
                self.db._conn.commit()
            else:
                raise ValueError(
                    f'ticket #{ticket_id} already claimed by session'
                    f" {live['session_id']} (heartbeat {live['heartbeat_at']})"
                )
        if live is not None and live['session_id'] == session_id:
            return dict(live)
        cur = self.db._conn.execute(
            'INSERT INTO ticket_execution'
            ' (ticket_id, workdir, session_id, status, plan_json, steps_json,'
            '  base_sha, heartbeat_at, created_at)'
            " VALUES (?, ?, ?, 'claimed', ?, ?, ?, ?, ?)",
            (
                ticket_id,
                self.project,
                session_id,
                json.dumps(plan_steps or []),
                json.dumps(
                    [{'text': s, 'status': 'todo', 'evidence': None,
                      **_parse_step_tags(s)}
                     for s in plan_steps or []]
                ),
                _head(self.workdir),
                _now(),
                _now(),
            ),
        )
        self.db._conn.commit()
        return self._by_id(cur.lastrowid)  # type: ignore[arg-type, return-value]

    def _newest_run_status(self, session_id: str) -> str | None:
        """The newest run row's status for a session, None when it has none.

        Terminal statuses ('completed' / 'failed' / 'gate_aborted' /
        'interrupted' — everything but 'running') are the R72 forensics
        verdict: the reaper, boot reconcile, and worker finish all write
        them, so 'not running' means verifiably dead."""
        row = self.db._conn.execute(
            'SELECT status FROM runs WHERE session_id = ?'
            ' ORDER BY started_at DESC, rowid DESC LIMIT 1',
            (session_id,),
        ).fetchone()
        return row['status'] if row else None

    def _take_over(self, live, session_id: str) -> dict:
        """Supersede a dead session's attempt (DE-4): mark it 'stale', open
        a new claimed attempt that inherits plan, steps (status + evidence),
        and waivers wholesale, and record the superseded attempt id."""
        self.db._conn.execute(
            "UPDATE ticket_execution SET status = 'stale' WHERE id = ?",
            (live['id'],),
        )
        cur = self.db._conn.execute(
            'INSERT INTO ticket_execution'
            ' (ticket_id, workdir, session_id, status, plan_json, steps_json,'
            '  waivers_json, superseded_attempt_id, base_sha, heartbeat_at, created_at)'
            " VALUES (?, ?, ?, 'claimed', ?, ?, ?, ?, ?, ?, ?)",
            (
                live['ticket_id'],
                self.project,
                session_id,
                live['plan_json'],
                live['steps_json'],
                live['waivers_json'] if live['waivers_json'] else '[]',
                live['id'],
                live['base_sha'],
                _now(),
                _now(),
            ),
        )
        self.db._conn.commit()
        return self._by_id(cur.lastrowid)  # type: ignore[arg-type, return-value]

    def heartbeat(self, attempt_id: int) -> None:
        cur = self.db._conn.execute(
            'UPDATE ticket_execution SET heartbeat_at = ? WHERE id = ? AND workdir = ?',
            (_now(), attempt_id, self.project),
        )
        self.db._conn.commit()
        if cur.rowcount == 0:
            raise KeyError(f'no execution attempt #{attempt_id}')

    def set_step(
        self, attempt_id: int, index: int, status: str, *,
        command: str | None = None,
        exit_code: int | None = None,
        key_output_line: str | None = None,
    ) -> dict:
        """Record one plan step. A 'done' step requires structured evidence
        (command, exit_code, key_output_line) — the evidence gate raises
        EvidenceError otherwise; non-done statuses are unaffected.
        Returns the updated step (marker keys like milestone/function are
        preserved, so triggers can read them)."""
        attempt = self._by_id(attempt_id)
        if attempt is None:
            raise KeyError(f'no execution attempt #{attempt_id}')
        steps = json.loads(attempt['steps_json'])
        if not (0 <= index < len(steps)):
            raise ValueError(f'step index {index} is out of range')
        evidence = None
        if status == 'done':
            evidence = _validated_evidence(index, command, exit_code, key_output_line)
        steps[index] = {**steps[index], 'status': status, 'evidence': evidence}
        self.db._conn.execute(
            'UPDATE ticket_execution SET steps_json = ?, heartbeat_at = ? WHERE id = ?',
            (json.dumps(steps), _now(), attempt_id),
        )
        self.db._conn.execute(
            "UPDATE tickets SET status = 'in_progress', updated_at = ?"
            ' WHERE id = ? AND workdir = ? AND status != \'done\'',
            (_now(), attempt['ticket_id'], self.project),
        )
        self.db._conn.commit()
        return steps[index]

    def release(self, attempt_id: int, status: str = 'released') -> None:
        if status not in ('released', 'done'):
            raise ValueError("status must be 'released' or 'done'")
        attempt = self._by_id(attempt_id)
        if attempt is None:
            raise KeyError(f'no execution attempt #{attempt_id}')
        if status == 'done':
            self._enforce_evidence_gate(attempt)
        self.db._conn.execute(
            'UPDATE ticket_execution SET status = ?, heartbeat_at = ? WHERE id = ?',
            (status, _now(), attempt_id),
        )
        self.db._conn.commit()
        if status == 'done':
            RoadmapStore(self.db).update_ticket(
                self.workdir, attempt['ticket_id'], status='done'
            )

    def attempts(self, ticket_id: int) -> list[dict]:
        """Full attempt lineage for a ticket, oldest first."""
        rows = self.db._conn.execute(
            'SELECT * FROM ticket_execution WHERE ticket_id = ? AND workdir = ?'
            ' ORDER BY id',
            (ticket_id, self.project),
        ).fetchall()
        return [dict(r) for r in rows]

    def resume_state(self, ticket_id: int) -> dict | None:
        row = self.db._conn.execute(
            'SELECT * FROM ticket_execution WHERE ticket_id = ? AND workdir = ?'
            ' ORDER BY id DESC LIMIT 1',
            (ticket_id, self.project),
        ).fetchone()
        return dict(row) if row else None

    def interrupted(self) -> list[dict]:
        """Discovery seam (DE-4): claimed attempts in this workdir whose
        session's newest run is verifiably dead — the work a replacement
        session can take over. Each row carries the resume anchors the
        bootstrap renders: done count and the first non-done step index."""
        rows = self.db._conn.execute(
            "SELECT * FROM ticket_execution"
            ' WHERE workdir = ? AND status = \'claimed\' ORDER BY id',
            (self.project,),
        ).fetchall()
        out = []
        for r in rows:
            run_status = self._newest_run_status(r['session_id'])
            if run_status is None or run_status == 'running':
                continue  # live session, or no run evidence: not interruptible
            steps = json.loads(r['steps_json'])
            done_count = sum(1 for s in steps if s.get('status') == 'done')
            next_index = next(
                (i for i, s in enumerate(steps) if s.get('status') != 'done'),
                None,
            )
            out.append({
                'ticket_id': r['ticket_id'],
                'attempt_id': r['id'],
                'session_id': r['session_id'],
                'run_status': run_status,
                'done_count': done_count,
                'next_step_index': next_index,
            })
        return out

    def next_phase(self, session_id: str) -> dict | None:
        """DE-7b (#299): the phase the session is heading into — the
        FIRST non-done step across its claimed attempts, with that step's
        function tag (None = main profile). The tag of the step actually
        being worked decides the phase: an untagged prefix runs on main and
        the boundary to a tagged function fires only when the work reaches
        that step. None when nothing is left (all done, or no claims)."""
        rows = self.db._conn.execute(
            "SELECT * FROM ticket_execution"
            " WHERE session_id = ? AND workdir = ? AND status = 'claimed'"
            ' ORDER BY id',
            (session_id, self.project),
        ).fetchall()
        for r in rows:
            for i, s in enumerate(json.loads(r['steps_json'])):
                if s.get('status') != 'done':
                    return {
                        'ticket_id': r['ticket_id'],
                        'attempt_id': r['id'],
                        'function': s.get('function'),
                        'step_index': i,
                    }
        return None

    def phase_handoff(self, nxt: dict) -> str:
        """DE-7b: the get-up-to-speed artifact a fresh phase session is
        seeded with — the ticket contract plus the resume-state render
        (steps, evidence, drift, evaluator findings). The claims store is
        the single source of what the next session needs to know."""
        tid = nxt['ticket_id']
        row = self.db._conn.execute(
            'SELECT title, body FROM tickets WHERE id = ? AND workdir = ?',
            (tid, self.project),
        ).fetchone()
        title = row['title'] if row else f'ticket #{tid}'
        function = nxt.get('function') or 'main'
        return (
            f'## Phase handoff: {function}\n\n'
            f'You are continuing ticket #{tid} ({title}) in a fresh session'
            f' staffed as `{function}`. Prior turns are not in your context;'
            ' everything you need is below. Continue with the first'
            ' non-done step — evidence rules apply (update_execution_step'
            ' with command, exit_code, key_output_line).\n\n'
            'Where the work stands:\n'
            + self.render_resume(tid)
        )

    def drift(self, ticket_id: int) -> dict:
        """Plan diffing (R9 thickener): compare the latest attempt's claimed
        plan against its actual step progress. Flags steps marked 'done'
        without structured evidence, legacy free-text evidence (demoted to
        'unverified'), and steps completed out of order."""
        state = self.resume_state(ticket_id)
        if state is None:
            raise KeyError(f'no execution history for ticket #{ticket_id}')
        return {'attempt_id': state['id'],
                **_drift_flags(json.loads(state['steps_json']))}

    def waive_drift(
        self, attempt_id: int, indices: list[int], reason: str,
    ) -> list[dict]:
        """Record an explicit waiver for drift-flagged step indices — the
        only bypass for the release gate (always-gated philosophy: bypasses
        exist but are recorded). Persisted on the attempt, rendered by the
        resume tool, auditable via waivers()."""
        attempt = self._by_id(attempt_id)
        if attempt is None:
            raise KeyError(f'no execution attempt #{attempt_id}')
        if not reason or not reason.strip():
            raise ValueError('a waiver needs a reason')
        if not indices:
            raise ValueError('a waiver needs at least one step index')
        already = set(indices) & self._waived_indices(attempt)
        if already:
            raise ValueError(
                f'step(s) {sorted(already)} already waived — one waiver per step'
            )
        flags = _drift_flags(json.loads(attempt['steps_json']))
        flaggable = set(flags['done_without_evidence']) | set(flags['out_of_order'])
        unknown = sorted(set(indices) - flaggable)
        if unknown:
            raise ValueError(
                f'step(s) {unknown} are not drift-flagged — waive only flagged'
                f' steps (flagged: {sorted(flaggable)})'
            )
        waivers = self._waivers(attempt)
        waivers.append({
            'indices': sorted(set(indices)),
            'reason': reason.strip(),
            'at': _now(),
        })
        self.db._conn.execute(
            'UPDATE ticket_execution SET waivers_json = ?'
            ' WHERE id = ? AND workdir = ?',
            (json.dumps(waivers), attempt_id, self.project),
        )
        self.db._conn.commit()
        return waivers

    def waivers(self, ticket_id: int) -> list[dict]:
        """Recorded waivers on the latest attempt (audit view)."""
        state = self.resume_state(ticket_id)
        if state is None:
            return []
        return self._waivers(state)

    def record_evaluation(self, attempt_id: int, record: dict) -> None:
        """Append one evaluator verdict record (DE-2) to the attempt's
        evaluations_json — the audit trail the cap counts and resume
        rendering reads."""
        attempt = self._by_id(attempt_id)
        if attempt is None:
            raise KeyError(f'no execution attempt #{attempt_id}')
        evaluations = self.evaluations(attempt_id)
        evaluations.append({**record, 'at': _now()})
        self.db._conn.execute(
            'UPDATE ticket_execution SET evaluations_json = ?'
            ' WHERE id = ? AND workdir = ?',
            (json.dumps(evaluations), attempt_id, self.project),
        )
        self.db._conn.commit()

    def evaluations(self, attempt_id: int) -> list[dict]:
        """Verdict records on one attempt, oldest first."""
        attempt = self._by_id(attempt_id)
        if attempt is None:
            raise KeyError(f'no execution attempt #{attempt_id}')
        raw = attempt.get('evaluations_json')
        return json.loads(raw) if raw else []

    def ticket_evaluations(self, attempt_id: int) -> list[dict]:
        """The verdicts that graded the ticket itself: what the cap counts and
        a release may rest on."""
        return [e for e in self.evaluations(attempt_id)
                if e.get('trigger') != CONSOLIDATION_TRIGGER]

    def close_objection(self, ticket_id: int, tree: str | None = None) -> str | None:
        """Why the evaluator's word does not let this ticket close, or None.

        Only the newest attempt counts, and on it only a verdict about the whole
        ticket: a milestone's PASS says nothing of the steps after it. With
        `tree` (see `content_tree`) a PASS counts for the files it graded.

        If the record carries `graded_workdir` (the evaluator graded a copy of
        the workdir), the files compared are the copy's: `content_tree` of
        `graded_workdir`, computed now - not the caller's `tree`. A copy that
        is gone (merged and removed) has no tree, so it compares nothing.
        """
        state = self.resume_state(ticket_id)
        if state is None:
            return 'nobody has worked on this ticket through a claim'
        if state['status'] == 'done':
            return None
        graded = [e for e in self.ticket_evaluations(state['id'])
                  if e.get('trigger') != 'milestone']
        if not graded:
            return 'the evaluator has not graded this work'
        last = graded[-1]
        verdict, summary = last.get('verdict'), last.get('summary') or 'no summary'
        if verdict == OVERRIDDEN:
            return None
        if verdict == 'PASS':
            graded_workdir = last.get('graded_workdir')
            if graded_workdir and Path(graded_workdir).resolve() != Path(self.workdir).resolve():
                tree = content_tree(graded_workdir)
            if tree and last.get('tree') and last['tree'] != tree:
                return 'files changed after the evaluator said PASS'
            return None
        return f'{verdict} - {summary}'

    def record_override(self, ticket_id: int, where: str) -> None:
        """The user closed this ticket without a PASS; kept on the attempt."""
        state = self.resume_state(ticket_id)
        if state is not None:
            self.record_evaluation(state['id'], {
                'trigger': 'override', 'verdict': OVERRIDDEN, 'findings': [],
                'summary': f'closed by the user in {where}, although: '
                           f'{self.close_objection(ticket_id)}'})

    def live_attempt(self, session_id: str) -> int | None:
        """The attempt this session is working on now, if it claimed one."""
        row = self.db._conn.execute(
            "SELECT id FROM ticket_execution WHERE session_id = ?"
            " AND workdir = ? AND status = 'claimed' ORDER BY id DESC LIMIT 1",
            (session_id, self.project),
        ).fetchone()
        return row['id'] if row else None

    def render_resume(self, ticket_id: int) -> str:
        """The resume-state render (the get_resume_state tool body): attempt
        line, per-step progress with evidence, drift, waivers, and the
        latest NEEDS_WORK findings — the next session's orientation read."""
        state = self.resume_state(ticket_id)
        if state is None:
            return (
                f'No execution history for ticket #{ticket_id} — claim it'
                ' and start fresh.'
            )
        steps = json.loads(state['steps_json'])
        lines = [
            f"attempt #{state['id']} [{state['status']}] by session"
            f" {state['session_id']}"
            f' (heartbeat {state["heartbeat_at"]})',
        ]
        plan = json.loads(state['plan_json'])
        for i, step in enumerate(steps or plan):
            text = step['text'] if 'text' in step else step
            st = step.get('status', 'todo') if isinstance(step, dict) else 'todo'
            ev = step.get('evidence') if isinstance(step, dict) else None
            line = f'- step {i} [{st}] {text}'
            if ev:
                line += f' — evidence: {ev}'
            lines.append(line)
        drift = self.drift(ticket_id)
        drift_bits = []
        if drift['done_without_evidence']:
            drift_bits.append(
                f"done-without-evidence steps {drift['done_without_evidence']}"
            )
        if drift['unverified_evidence']:
            drift_bits.append(
                'unverified (legacy free-text) evidence on steps'
                f" {drift['unverified_evidence']}"
            )
        if drift['out_of_order']:
            drift_bits.append(f"out-of-order steps {drift['out_of_order']}")
        if drift_bits:
            lines.append('drift: ' + '; '.join(drift_bits)
                         + ' — reconcile before finishing')
        for waiver in self.waivers(ticket_id):
            lines.append(
                f"waived: steps {waiver['indices']} — {waiver['reason']}"
            )
        needs_work = [
            e for e in self.evaluations(state['id'])
            if e.get('verdict') == 'NEEDS_WORK'
        ]
        if needs_work:
            latest = needs_work[-1]
            lines.append(
                f"evaluator: NEEDS_WORK ({latest.get('trigger')} —"
                f" {latest.get('summary')})"
            )
            for f in latest.get('findings', []):
                where = f.get('file', '?') + (
                    f':{f["symbol"]}' if f.get('symbol') else '')
                lines.append(
                    f'  - {where} [{f.get("severity", "?")}]'
                    f' {f.get("note", "")}'
                )
        return '\n'.join(lines)

    def _enforce_evidence_gate(self, attempt: dict) -> None:
        """Release-time gate (DE-1): a 'done' release requires every done
        step to carry structured evidence and ordered progress; waived
        indices are exempt."""
        flags = _drift_flags(json.loads(attempt['steps_json']))
        blocked = sorted(
            (set(flags['done_without_evidence']) | set(flags['out_of_order']))
            - self._waived_indices(attempt)
        )
        if blocked:
            raise EvidenceError(
                f'cannot release attempt #{attempt["id"]} as done: step(s)'
                f' {blocked} lack verified evidence or ran out of order.'
                ' Complete them with update_execution_step (command,'
                ' exit_code, key_output_line) or explicitly waive_drift('
                'indices, reason) — waivers are recorded on the attempt.'
            )

    def _waivers(self, attempt: dict) -> list[dict]:
        raw = attempt.get('waivers_json')
        return json.loads(raw) if raw else []

    def _waived_indices(self, attempt: dict) -> set[int]:
        return {i for w in self._waivers(attempt) for i in w['indices']}

    def _by_id(self, attempt_id: int) -> dict | None:
        row = self.db._conn.execute(
            'SELECT * FROM ticket_execution WHERE id = ? AND workdir = ?',
            (attempt_id, self.project),
        ).fetchone()
        return dict(row) if row else None


def build_execution_toolset(
    store: ExecutionStore, session_id: str, evaluator=None, approvals=None,
) -> FunctionToolset:
    """Agent tools for resumable ticket execution. First move on a claimed
    ticket is get_resume_state, not re-deriving everything from git.

    `evaluator` (#296 DE-2): a WorkEvaluator seam. When set, a 'done'
    release and a milestone-flagged step completion each trigger an
    evaluation pass (persisted, capped); without one the triggers skip with
    an honest note.

    With an evaluator, a 'done' release needs its PASS in every mode (R111).
    NEEDS_WORK goes back to the agent; no verdict, or a spent cap, goes to the
    user, who alone can close the ticket anyway.

    `approvals` (#300 DE-6): the session's policy. In 'assisted' mode a
    released 'done' emits the ONE publish-cycle gate card at convergence;
    in 'unattended' the flag pre-authorized it at run start.
    """

    active: list[int] = []

    def _attempt() -> int:
        if not active:
            raise LookupError('No active claim — call claim_ticket first.')
        return active[-1]

    async def _evaluate(trigger: str, step_index: int | None = None,
                        ticket_id: int | None = None, copy: str = '') -> dict:
        """One evaluator pass on the active attempt: capped, and never fails
        the calling tool."""
        attempt_id = _attempt()
        assert evaluator is not None
        evaluations = store.ticket_evaluations(attempt_id)
        if sum(e.get('verdict') != 'PASS' for e in evaluations) >= EVALUATOR_CAP:
            if evaluations[-1].get('verdict') != 'NEEDS_OPERATOR':
                store.record_evaluation(attempt_id, {
                    'trigger': trigger,
                    'verdict': 'NEEDS_OPERATOR',
                    'findings': [],
                    'summary': (
                        f'evaluator cap ({EVALUATOR_CAP}) exhausted without'
                        f' PASS; last: {evaluations[-1].get("summary")}'
                    ),
                })
            return store.ticket_evaluations(attempt_id)[-1]
        ticket_id = ticket_id if ticket_id is not None else _ticket_id_of(attempt_id)
        try:
            if copy:
                return await evaluator.evaluate(
                    ticket_id, attempt_id, trigger=trigger, step_index=step_index,
                    copy=copy)
            return await evaluator.evaluate(
                ticket_id, attempt_id, trigger=trigger, step_index=step_index)
        except Exception as exc:  # noqa: BLE001 - evaluation never kills the tool
            record: dict = {'trigger': trigger, 'step_index': step_index,
                      'verdict': NO_VERDICT, 'findings': [],
                      'summary': f'evaluation failed: {type(exc).__name__}: {exc}'}
            store.record_evaluation(attempt_id, record)
            return record

    async def _run_evaluation(trigger: str, step_index: int | None = None,
                              ticket_id: int | None = None, copy: str = '') -> str:
        """`_evaluate`, as the agent reads it."""
        if evaluator is None:
            return '(evaluation skipped: no evaluator configured)'
        record = await _evaluate(trigger, step_index, ticket_id, copy=copy)
        if record.get('verdict') == 'NEEDS_OPERATOR':
            return (f'NEEDS_OPERATOR: {record.get("summary")}.'
                    ' Stop looping and tell the user.')
        return '\n'.join([
            f'evaluation [{trigger}]: {record.get("verdict")} — {record.get("summary")}',
            *(f'- {f.get("file", "?")} {f.get("symbol") or ""}: {f.get("note", "")}'
              for f in record.get('findings') or [] if isinstance(f, dict))])

    async def _keep_open(attempt_id: int) -> str | None:
        """Why this attempt may not close its ticket, or None when it may."""
        if evaluator is None:
            return None
        ticket_id = _ticket_id_of(attempt_id)
        tree = await asyncio.to_thread(content_tree, store.workdir)
        if store.close_objection(ticket_id, tree) is None:
            return None
        report = await _run_evaluation('release')
        record = store.ticket_evaluations(attempt_id)[-1:]
        if report.startswith('evaluation [release]: PASS'):
            return None
        if not record or record[-1].get('verdict') not in (NO_VERDICT, 'NEEDS_OPERATOR'):
            return (
                f'release blocked, ticket #{ticket_id} stays open. {report}\n'
                'Fix the findings and release again; evaluate_work grades without'
                f' releasing. After {EVALUATOR_CAP} passes without a PASS the user'
                ' decides.')
        why = f'{record[-1]["verdict"]}: {record[-1].get("summary")}'
        if await ask_to_close(approvals, ticket_id, why):
            store.record_override(ticket_id, 'the chat')
            return None
        return (
            f'release blocked, ticket #{ticket_id} stays open. {report}\n'
            'Do not try again: tell the user what the evaluator said. Only they can'
            ' close it without a PASS, by setting it to done in the Planning panel.')

    def _why_closed(attempt_id: int) -> str:
        if evaluator is None:
            return '\n(evaluation skipped: no evaluator configured)'
        last = (store.ticket_evaluations(attempt_id) or [{}])[-1]
        return f'\nevaluation: {last.get("verdict", "PASS")} — {last.get("summary", "")}'

    def _ticket_id_of(attempt_id: int) -> int:
        attempt = store._by_id(attempt_id)
        return attempt['ticket_id'] if attempt else 0

    async def _converge_publish(approvals) -> str:
        """DE-6 (#300): publish authorization at release convergence.
        assisted: ONE gate card via the pending-gate machinery whose
        approval sets publish_authorized (push consent is not merge
        consent); unattended: preauthorized from the flag at run start.
        No long-run mode: nothing happens here."""
        if approvals is None:
            return ''
        mode = getattr(approvals, 'mode', None)
        if mode not in ('assisted', 'unattended'):
            return ''
        from .longrun import PUBLISH_SCOPE

        if mode == 'unattended':
            return (
                '\npublish cycle preauthorized by the flag: push'
                ' codingdude/longrun-* and open a DRAFT PR — merge and'
                ' draft->ready stay gated.'
            )
        if approvals.publish_authorized:
            return '\npublish cycle already authorized.'
        if approvals.ask is None:
            return (
                '\npublish needs the operator (no gate channel in this'
                ' run): push stays always-gated.'
            )
        answer = await approvals.ask(
            'PUBLISH AUTHORIZE — ' + PUBLISH_SCOPE + '?')
        if answer in ('approve', 'pattern'):
            approvals.publish_authorized = True
            return (
                '\npublish cycle authorized: push codingdude/longrun-* and'
                ' open a DRAFT PR. Merge and draft->ready stay gated.'
            )
        return '\npublish declined — the run stays local.'

    async def claim_ticket(ticket_id: int, plan_steps: list[str] | None = None) -> str:
        """Claim a ticket for this session with an ordered plan; resumes your own claim if you already hold it."""
        try:
            attempt = store.claim(ticket_id, session_id, plan_steps=plan_steps)
        except ValueError as exc:
            return f'Cannot claim ticket #{ticket_id}: {exc}'
        active.append(attempt['id'])
        result = f"Attempt #{attempt['id']} claimed on ticket #{ticket_id}. Call get_resume_state if resuming."
        # DE-7b (#299): the staffing plan is operator-visible at claim
        # approval — the function tags ride the live tool-call args, the
        # result line names them in plan order.
        functions: list[str] = []
        for step in json.loads(attempt['steps_json']):
            fn = step.get('function')
            if fn and fn not in functions:
                functions.append(fn)
        if functions:
            result += '\nstaffing: ' + ' -> '.join(functions)
        return result

    async def update_execution_step(
        index: int, status: str, *,
        command: str | None = None,
        exit_code: int | None = None,
        key_output_line: str | None = None,
    ) -> str:
        """Record plan-step progress ('todo'|'done'). A 'done' step requires
        structured evidence from a check you actually ran: command (the
        verification command), exit_code (its exit code), key_output_line
        (the output line proving it, e.g. "3 passed"). Free text is not
        evidence; run the check, then record it."""
        try:
            step = store.set_step(_attempt(), index, status, command=command,
                                  exit_code=exit_code,
                                  key_output_line=key_output_line)
        except EvidenceError as exc:
            return str(exc)
        result = f'step {index} → {status}' + (
            ' (evidence recorded)' if status == 'done' else ''
        )
        if status == 'done' and step.get('milestone'):
            # DE-2 boundary evaluation: milestones are graded when completed
            # — catching drift mid-course while it is cheap to fix.
            result += '\n' + await _run_evaluation('milestone', step_index=index)
        return result

    async def heartbeat_claim() -> str:
        """Keep the current claim alive (call periodically during long work)."""
        store.heartbeat(_attempt())
        return 'heartbeat ok'

    async def release_ticket(status: str = 'released') -> str:
        """Finish the claim: 'done' (closes the ticket) or 'released' (steps aside).
        'done' is blocked while steps lack verified evidence or ran out of order,
        and until the evaluator says PASS; it is asked when you release."""
        attempt_id = _attempt()
        if status == 'done':
            # The evidence first: it costs nothing, and grading takes minutes.
            attempt = store._by_id(attempt_id)
            try:
                store._enforce_evidence_gate(attempt or {})
            except EvidenceError as exc:
                return str(exc)
            blocked = await _keep_open(attempt_id)
            if blocked:
                return blocked
        try:
            store.release(attempt_id, status)
        except EvidenceError as exc:
            return str(exc)
        result = f'attempt #{attempt_id} → {status}'
        if status == 'done':
            result += _why_closed(attempt_id)
            result += await _converge_publish(approvals)
        active.pop()
        return result

    async def waive_drift(indices: list[int], reason: str) -> str:
        """Explicitly waive drift-flagged steps (missing evidence / out of
        order) with a reason; the recorded waiver is the only bypass for the
        release gate and stays visible on the attempt."""
        try:
            waivers = store.waive_drift(_attempt(), indices, reason)
        except ValueError as exc:
            return f'waiver not recorded: {exc}'
        last = waivers[-1]
        return (
            f"waived steps {last['indices']} — {last['reason']}"
            ' (recorded on the attempt; visible in resume_state)'
        )

    async def evaluate_work(ticket_id: int, branch: str = '', worktree: str = '') -> str:
        """Run one evaluator pass on the active attempt: a fresh read-only
        session grades the work against this ticket's contract (verdict
        PASS/NEEDS_WORK + findings, persisted on the attempt; capped at 3
        passes per attempt). With `branch` or `worktree` given, the pass
        grades that copy instead of the session workdir."""
        if branch and worktree:
            return 'give branch or worktree, not both'
        return await _run_evaluation('manual', ticket_id=ticket_id, copy=branch or worktree)

    async def get_resume_state(ticket_id: int) -> str:
        """Read the resume state for a ticket: who claimed it, plan, per-step progress and evidence."""
        return store.render_resume(ticket_id)

    return FunctionToolset([
        claim_ticket,
        update_execution_step,
        heartbeat_claim,
        release_ticket,
        waive_drift,
        evaluate_work,
        get_resume_state,
    ])
