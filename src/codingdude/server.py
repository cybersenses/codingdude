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
"""CodingDude web server: sessions + runs, bridging worker events to SSE.

Per ADR-0002 the server never runs the agent itself: each accepted run spawns a
worker subprocess that connects back over a local WebSocket; the server bridges
those events to browser-facing SSE in AG-UI shape and persists state to SQLite
(the worker shares the same DB).
"""

import asyncio
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .config import config_home, worker_log_path
from .db import Database
from .events import TERMINAL_EVENTS

# Module-level so tests can patch the loader seam (bundled package data).
from .scaffold import _bundled_checklists

HOST = '127.0.0.1'  # localhost only, by design

# When this server process started — surfaced in the UI so a restart is
# visible (a stale server shows an old boot time).
_STARTED_AT = datetime.now(UTC).isoformat()

# How long a finished run's channel stays reapable-but-replayable after the
# worker exits with a delivered terminal. Long enough that any EventSource
# auto-reconnect replays the terminal and settles (frontend hardening rides
# on this); short enough not to leak channels all session.
_TERMINAL_REPLAY_GRACE_S = 300

# How long the map-build route waits for the scan+build pair before answering
# 202 (#379). Measured 2.1 s + 1.0 s on this repo at 621 files, so every
# ordinary checkout gets its receipt inline; a tree big enough to outlast this
# gets a 202 and the panel polls /map/state, which it already does.
MAP_SETTLE_BUDGET_S = 20

# Background map builds, held until they finish (#379): an unreferenced task is
# eligible for garbage collection, and a build that vanished after its 202 would
# leave the panel polling a lock with nothing behind it.
_map_builds: set[asyncio.Task] = set()
# #148 janitor: independent watchdog over spawned workers. Interval between
# sweeps; boot timeout = how long a live worker may stay without connecting
# its WebSocket before we conclude it never booted (silent spawn failure).
_JANITOR_INTERVAL_S = 2.0
_BOOT_TIMEOUT_S = 60.0


_CHECKOUT = Path(__file__).resolve().parents[2]

#: What feeds the bundle, relative to `frontend/`: the same list as
#: `BUNDLE_INPUT_PATHS` in frontend/buildStamp.js, held together by a test.
_BUNDLE_INPUT_PATHS = (
    'src', 'public', 'index.html', 'vite.config.js', 'buildStamp.js',
    'package.json', 'package-lock.json', 'tsconfig.json',
)


def _git_sha() -> str:
    """Short git SHA of the running checkout, or '' if unavailable."""
    try:
        out = subprocess.run(
            ['git', 'rev-parse', '--short', 'HEAD'],
            cwd=_CHECKOUT,
            capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() if out.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def _bundle_inputs_changed(built: str) -> bool | None:
    """Whether what feeds the bundle differs between `built` and HEAD.

    None when git cannot say, such as for a commit this checkout does not have.
    """
    try:
        code = subprocess.run(
            ['git', 'diff', '--quiet', built, 'HEAD', '--',
             *(f'frontend/{path}' for path in _BUNDLE_INPUT_PATHS)],
            cwd=_CHECKOUT, capture_output=True, timeout=5,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: False, 1: True}.get(code)


def _bundle_predates(sha: str, head: str) -> bool | None:
    """Whether the UI has changed since the commit the bundle names.

    A later commit that leaves the UI alone does not make the bundle stale: a
    rebuild would produce the same one (issue 307). None when either side is
    unknown: the build stamps the literal `unknown` when git cannot be run, and
    that compares to nothing.
    """
    built = sha.removesuffix('-dirty')
    if not built or built == 'unknown' or not head:
        return None
    return built != head and _bundle_inputs_changed(built)


def _ui_stamp(head: str) -> dict | None:
    """#382: what the built bundle says about itself, or None without one.

    `frontend/dist` is gitignored and built on demand, so the bundle the server
    serves can go on naming a commit that is no longer the running one. The
    build writes `build-stamp.json` next to `index.html` (frontend/buildStamp.js)
    carrying the same `<sha>` the footer shows; reporting it beside `_git_sha()`
    is what turns that staleness into an observable field.
    """
    path = _frontend_dist() / 'build-stamp.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    sha = str(data.get('sha') or '')
    return {
        'sha': sha,
        'built_at': str(data.get('built_at') or ''),
        'stale': _bundle_predates(sha, head),
    }


def _image_extension(data: bytes) -> str:
    """Sniff the real media type so a JPEG upload isn't stored as `.png`."""
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return '.png'
    if data[:3] == b'\xff\xd8\xff':
        return '.jpg'
    return '.png'


#: What a run is waiting for after an event; events not named change nothing.
_WAITING = {
    'ASK_USER': 'ask', 'GATE_REQUEST': 'gate',
    'ASK_USER_RESOLVED': '', 'GATE_RESOLVED': '',
    **dict.fromkeys(TERMINAL_EVENTS, ''),
}


class RunIn(BaseModel):
    prompt: str
    model: str | None = None
    yolo: bool = False
    budget: float | None = None
    fix_loop: bool = False
    image_b64: str | None = None  # base64 data-URL payload (no prefix)
    # #297 REQ-6: long-run work-mode level — per-run, opt-in, validated
    # fail-fast (unknown levels are a 422, never a silent default).
    long_run: Literal['assisted', 'unattended'] | None = None
    # R100: per-run OTel recording. None = `[telemetry] enabled` decides;
    # True/False is the chat panel's trace checkbox, forced either way.
    telemetry: bool | None = None
    # #505: with an id, a session that is working gets this as a message to the
    # running agent. Without one, the new run replaces the running one.
    message_id: str | None = None


class RunChannel:
    """Bridges worker WebSocket events to SSE subscribers.

    Broadcast semantics (R31): every subscriber gets the full event stream —
    a second tab or a late reattach must never steal the terminal event and
    starve another consumer into a perpetual 'still working' state. Events
    are kept in a replay history so subscribers attaching mid-run catch up.
    """

    _HISTORY_CAP = 5000

    def __init__(self, run_id: str, session_id: str, registry: dict):
        self.run_id = run_id
        self.session_id = session_id
        self.registry = registry
        self.history: list[dict] = []
        self.subscribers: set[asyncio.Queue] = set()
        self.inbox: asyncio.Queue = asyncio.Queue()  # server → worker (approvals)
        self.worker: subprocess.Popen | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        # R72 #264: worker stderr lands here (set at spawn); the reaper reads
        # the tail as the only evidence for a pre-boot death.
        self.stderr_path: Path | None = None
        # #148: worker-lifecycle visibility that does not depend on the ws.
        self.boot_seen = False       # worker connected its WebSocket
        self.created = time.monotonic()
        self.reaped = False          # _reap_worker already handled this run
        # #504: the project folder this run occupies, '' when it has its own
        # copy, and what to do with that copy once the worker is gone.
        self.occupies = ''
        self.on_exit: Callable[[], object] | None = None
        self.prompt = ''
        self.waiting = ''            # 'ask' | 'gate' while it needs the user
        self.sent = 0                # events broadcast so far, the SSE ids
        # #505: messages sent while this run works, until the agent stored them.
        self.unread: dict[str, RunIn] = {}
        self.closed = False          # takes no more messages
        self.lock = threading.Lock() # a message and the run's end, one at a time
        self.on_unread: Callable[[list[RunIn]], object] | None = None

    def live(self) -> bool:
        """Starting or working. A worker that delivered its terminal event is
        only finishing its own bookkeeping."""
        return not self.closed and not self.saw_terminal() and (
            self.worker is None or self.worker.poll() is None)

    def take(self, body: 'RunIn') -> bool:
        """Hand a message to the working agent; False when the run is over.

        An image needs a model chosen for it, so that message is not handed
        over: it stays unread and becomes the next run.
        """
        with self.lock:
            if not self.live():
                return False
            self.unread[body.message_id or ''] = body
        message = {'type': 'USER_MESSAGE', 'id': body.message_id, 'text': body.prompt}
        self.push({**message, 'next_run': bool(body.image_b64)})
        if not body.image_b64:
            self.send_to_worker(message)
        return True

    def _settle_messages(self, event: dict) -> None:
        """Forget what the agent stored. What a finished or failed run never
        read starts the next one; after a stop it goes back to the user."""
        kind = event.get('type')
        with self.lock:
            if kind == 'USER_MESSAGE_STORED':
                self.unread.pop(event.get('id', ''), None)
            if kind not in TERMINAL_EVENTS or self.closed:
                return
            self.closed = True
            left, self.unread = list(self.unread.values()), {}
        if left and self.on_unread and kind in ('RUN_FINISHED', 'RUN_ERROR'):
            # Starting a run can wait for the old worker: not on the event loop.
            threading.Thread(target=self.on_unread, args=(left,), daemon=True).start()

    def close(self) -> None:
        """The user stopped this run: nothing sent from now on belongs to it."""
        with self.lock:
            self.closed, self.unread = True, {}

    def _broadcast(self, event: dict) -> None:
        self._settle_messages(event)
        self.waiting = _WAITING.get(event.get('type', ''), self.waiting)
        self.sent += 1
        self.history.append(event)
        if len(self.history) > self._HISTORY_CAP:
            del self.history[: len(self.history) - self._HISTORY_CAP]
        for q in list(self.subscribers):
            q.put_nowait((self.sent, event))

    def push(self, event: dict) -> None:
        # Sync endpoints run in threadpool threads: marshal onto the loop once
        # it exists, before that rely on single-producer safety.
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._broadcast, event)
        else:
            self._broadcast(event)

    def saw_terminal(self) -> bool:
        return any(e.get('type') in TERMINAL_EVENTS for e in self.history)

    def send_to_worker(self, message: dict) -> None:
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.inbox.put_nowait, message)
        else:
            self.inbox.put_nowait(message)

    async def sse(self):
        loop = asyncio.get_running_loop()
        self.loop = loop
        queue: asyncio.Queue = asyncio.Queue()
        self.subscribers.add(queue)
        logging.getLogger('codingdude.server').info(
            'SSE_ATTACH run=%s subscribers=%d', self.run_id, len(self.subscribers))
        try:
            # The id lets a browser that reconnects skip what it already has:
            # the replay below starts at the beginning every time (#504).
            replay = list(self.history)
            for seq, event in enumerate(replay, self.sent - len(replay) + 1):
                yield f'id: {seq}\ndata: {json.dumps(event)}\n\n'
                if event.get('type') in TERMINAL_EVENTS:
                    return
            while True:
                seq, event = await queue.get()
                yield f'id: {seq}\ndata: {json.dumps(event)}\n\n'
                if event.get('type') in TERMINAL_EVENTS:
                    return
        finally:
            self.subscribers.discard(queue)
            logging.getLogger('codingdude.server').info(
                'SSE_DETACH run=%s subscribers=%d terminal_seen=%s',
                self.run_id, len(self.subscribers), self.saw_terminal())
            # Reap only dead runs: a live worker must stay cancellable even if
            # the browser's EventSource dropped (reconnect, refresh, sleep).
            if self.worker is None or self.worker.poll() is not None:
                logging.getLogger('codingdude.server').info(
                    'WORKER_GONE run=%s worker_pid=%s exit=%s',
                    self.run_id,
                    self.worker.pid if self.worker else None,
                    self.worker.poll() if self.worker else None,
                )
                self.registry.pop(self.run_id, None)


async def _reap_worker(channel, db: 'Database | None' = None) -> None:
    """Watch a run's worker process after its ws closes; reap on exit (R31).

    If the worker exited without delivering a terminal event, synthesize a
    RUN_ERROR so any attached consumer settles instead of waiting forever on
    a dead run (live symptom: UI 'still working' 300s+ after the worker died).
    Idempotent (#148): the janitor and the ws teardown may both call this.

    R72 #264: the worker's stderr is captured at spawn (channel.stderr_path),
    so a pre-boot death (trampoline failure, ImportError) now carries its own
    evidence: the tail is logged and folded into the RUN_ERROR message.

    #369: the worker's own log tells a second death apart — WORKER_TERMINAL_DROPPED
    means it finished and the socket died before the terminal event arrived, which
    is not a crash (live run L_AssjFaqRA: 23 minutes of landed work reported to the
    operator as "exited unexpectedly").
    """
    log = logging.getLogger('codingdude.server')
    if channel.reaped:
        return
    worker = channel.worker
    if worker is None:
        return
    channel.reaped = True
    while worker.poll() is None:
        await asyncio.sleep(0.5)
    log.info(
        'WORKER_EXITED run=%s worker_pid=%s exit=%s terminal_seen=%s',
        channel.run_id, worker.pid, worker.returncode, channel.saw_terminal())
    if channel.on_exit is not None:
        # #504: the session's copy goes when nothing in it can be lost.
        try:
            await asyncio.to_thread(channel.on_exit)
        except Exception:  # noqa: BLE001 - a kept copy is harmless, a dead reaper is not
            log.warning('SESSION_COPY_CHECK_FAILED run=%s', channel.run_id, exc_info=True)
    # #369: one read of the worker log decides both the durable row and the
    # RUN_ERROR below, so the two surfaces cannot disagree about the death.
    terminal_lost = (
        not channel.saw_terminal()
        and _terminal_was_dropped(channel.session_id, channel.run_id))
    if db is not None:
        db.record_run_end(
            channel.run_id, _terminal_status(channel, terminal_lost=terminal_lost),
            exit_code=worker.returncode)
    if not channel.saw_terminal():
        stderr_tail = _read_tail(channel.stderr_path)
        if stderr_tail:
            log.warning(
                'WORKER_STDERR run=%s worker_pid=%s tail: %s',
                channel.run_id, worker.pid, stderr_tail)
        if terminal_lost:
            log.warning(
                'WORKER_TERMINAL_LOST run=%s worker_pid=%s exit=%s — worker log '
                'says it finished and could not deliver its terminal event',
                channel.run_id, worker.pid, worker.returncode)
            channel.push({
                'type': 'RUN_ERROR',
                'code': 'terminal_lost',
                'message': f'run {channel.run_id} finished, but its terminal '
                           f'event was lost when the worker connection dropped '
                           f'— the work is persisted, so check the run trace '
                           f'before redoing it.',
            })
        else:
            hint = ''
            if stderr_tail:
                hint_lines = _stderr_hint(stderr_tail)
                if hint_lines:
                    hint = ' stderr: ' + ' '.join(hint_lines.split())[-400:]
            channel.push({
                'type': 'RUN_ERROR',
                'code': 'worker_died',
                'message': f'worker exited unexpectedly (code {worker.returncode}) '
                           f'— run {channel.run_id} did not finish.{hint}',
            })
        # Brief grace so subscribers consume the synthesized terminal, then reap.
        await asyncio.sleep(2.0)
    else:
        # Terminal already delivered: keep the channel so EventSource
        # auto-reconnects REPLAY the history (incl. the terminal) and settle
        # idempotently instead of 404-ing into the frontend error loop.
        await asyncio.sleep(_TERMINAL_REPLAY_GRACE_S)
    channel.registry.pop(channel.run_id, None)


_STDERR_TAIL_BYTES = 2000
# #369: the worker log keeps its own R31 stream — boot banner, then the drain
# chatter that follows a mid-run drop — so the evidence window is wider than the
# stderr one, which only ever holds a pre-boot failure.
_WORKER_LOG_TAIL_BYTES = 64 * 1024

#: #369: the worker's own record that it finished but could not deliver its
#: terminal event. It exists only in the worker log — the socket that would have
#: carried the terminal is the thing that died.
_TERMINAL_DROPPED_MARKER = 'WORKER_TERMINAL_DROPPED'

# #287: the stderr tail of a healthy-spawned worker is dominated by MCP
# child-process startup chatter (Go-style time=/level= log lines, server
# banners, CLI arg warnings) — none of it is the cause of a worker death.
_STDERR_NOISE_PREFIXES = ('time=',)
_STDERR_NOISE_MARKERS = (
    'level=', 'restricted to the os temp directory', 'unknown arguments',
    'mcp server', 'server session ended', 'listening on',
)


def _stderr_hint(tail: str) -> str:
    """Worker-relevant lines of a stderr tail, for the RUN_ERROR hint.

    The WORKER_STDERR warning log keeps the full tail (server-side
    forensics, #264); only the user-facing hint is filtered so MCP startup
    chatter is not presented as the cause of a worker death."""
    lines = [ln.strip() for ln in tail.splitlines()]
    keep = [
        ln for ln in lines
        if ln
        and not ln.startswith(_STDERR_NOISE_PREFIXES)
        and not any(marker in ln.lower() for marker in _STDERR_NOISE_MARKERS)
    ]
    return '\n'.join(keep).strip()


def _read_tail(path, max_bytes: int = _STDERR_TAIL_BYTES) -> str:
    """Last chunk of a worker log file; '' when absent/unreadable."""
    if path is None:
        return ''
    try:
        with open(path, 'rb') as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read().decode('utf-8', errors='replace').strip()
    except OSError:
        return ''


def _terminal_was_dropped(session_id: str, run_id: str) -> bool:
    """True when this run's worker logged that it dropped its terminal event.

    #369: the worker log is keyed on the session, so it outlives a run — the
    marker is matched against this run's id, never on its own, or a previous
    drop would launder this run's crash.
    """
    tail = _read_tail(worker_log_path(session_id, config_home()), _WORKER_LOG_TAIL_BYTES)
    return f'{_TERMINAL_DROPPED_MARKER} run={run_id}' in tail


_TRACE_TAIL_WINDOW_BYTES = 64 * 1024
_TRACE_TAIL_MAX_LIMIT = 1000


def _trace_tail_lines(trace_file: Path, limit: int) -> list[str]:
    """Last `limit` complete lines of a jsonl file without reading it whole.

    #286: /trace used to read_text().splitlines() the entire trace per call
    (264MB live here, 531MB on a reviewed install) while the frontend calls
    it 3x per session load. The window grows from the end until it holds
    `limit` complete lines or reaches file start; the first line of a
    window that doesn't begin at offset 0 is partial (cut mid-line) and is
    dropped.
    """
    size = trace_file.stat().st_size
    window = _TRACE_TAIL_WINDOW_BYTES
    with trace_file.open('rb') as fh:
        while True:
            start = max(0, size - window)
            fh.seek(start)
            lines = fh.read().decode('utf-8', errors='replace').splitlines()
            if start:
                lines = lines[1:]  # first line is partial — drop it
            if len(lines) >= limit or start == 0:
                return lines[-limit:]
            window *= 4


def _terminal_status(channel, *, terminal_lost: bool = False) -> str:
    """Durable end-state for the runs row, derived from channel history.

    #369: `terminal_lost` is the worker telling us it finished and could not
    deliver its terminal event. That row is 'interrupted' -- the value a
    cancelled run already uses for "ended without a delivered terminal" -- not
    'failed', which would call work that landed a failure.
    """
    terminals = [e['type'] for e in channel.history
                 if e['type'] in TERMINAL_EVENTS]
    if terminals and terminals[-1] == 'RUN_FINISHED':
        return 'completed'
    if terminals and terminals[-1] == 'RUN_CANCELLED':
        # 'cancelled' is not in the runs CHECK constraint (db.py) — mapping to
        # 'interrupted' keeps record_run_end from crashing the reaper on every
        # user-cancelled run.
        return 'interrupted'
    if terminal_lost:
        return 'interrupted'
    return 'failed'


async def _run_janitor(channels: dict, db: Database) -> None:
    """#148: sweep channels so no run can hang invisibly.

    The R31 reaper was armed only in the worker-ws endpoint's `finally` — a
    worker that died before ever connecting (silent spawn failure after a
    bounce, live run -cnQwMpicBI) armed nothing: no reaper, no RUN_ERROR, a
    runs row stuck 'running', a UI waiting forever. The janitor covers both
    halves without depending on the ws lifecycle:

    - exited worker → run the (idempotent) reaper;
    - live worker that never connected within _BOOT_TIMEOUT_S → treat as a
      failed boot, terminate it (the reaper then settles the run);
    - #238: bound the WAL — each sweep attempts an idle TRUNCATE checkpoint
      past 4 MB (see Database.checkpoint_idle).
    """
    log = logging.getLogger('codingdude.server')
    while True:
        await asyncio.sleep(_JANITOR_INTERVAL_S)
        # #238: bound the WAL each sweep — TRUNCATE-checkpoint past 4 MB on a
        # short-timeout connection so busy locks can't stall the loop.
        try:
            await asyncio.to_thread(db.checkpoint_idle)
        except Exception:  # noqa: BLE001 -- housekeeping must never kill the janitor
            log.warning('idle WAL checkpoint failed', exc_info=True)
        for channel in list(channels.values()):
            worker = channel.worker
            if worker is None:
                continue
            if worker.poll() is not None:
                if not channel.reaped:
                    asyncio.create_task(_reap_worker(channel, db))
            elif (not channel.boot_seen
                    and time.monotonic() - channel.created > _BOOT_TIMEOUT_S):
                log.info(
                    'WORKER_NEVER_BOOTED run=%s worker_pid=%s — terminating',
                    channel.run_id, worker.pid)
                worker.terminate()


# R107 (ADR #207): the memory compactor's own cadence. Slow on purpose — a
# sweep is CPU and disk work nobody asked for, the request path never waits on
# it, and the backlog it drains only grows one conversation at a time.
_COMPACTOR_INTERVAL_S = 60.0
#: Parts archived per sweep. Bounded so one sweep cannot monopolise the shared
#: database while a run is writing to it.
_COMPACTOR_BATCH = 20


async def _run_memory_compactor(db: Database, home: Path) -> None:
    """R107 (ADR #207): archive old context between turns, never inside one.

    Sibling of `_run_janitor` and always on, for the same reason: the
    compaction the request path can do is bounded by what it may touch and by
    having to finish before the model call, so it reclaims ~0-1k tokens of a
    ~72k history (measured). This loop is not awaited by any request — it
    walks the newest session first and works backwards, one bounded batch per
    sweep, so the next turn's prompt gets smaller without ever waiting.
    """
    from .memory_compactor import MemoryCompactor
    from .memory_summary import summarise_while_idle

    log = logging.getLogger('codingdude.server')
    while True:
        await asyncio.sleep(_COMPACTOR_INTERVAL_S)
        try:
            compactor = MemoryCompactor(db, home=home)
            out = await asyncio.to_thread(compactor.sweep, batch=_COMPACTOR_BATCH)
        except Exception:  # noqa: BLE001 -- housekeeping must never kill the loop
            log.warning('memory compaction sweep failed', exc_info=True)
            continue
        try:
            from .config import load_config

            if written := await summarise_while_idle(db, load_config()):
                log.info('MEMORY_SUMMARISED %s', written)
        except Exception:  # noqa: BLE001 -- the plain digests stay
            log.warning('memory summary pass failed', exc_info=True)
        if out.get('archived') or out.get('memory_archived'):
            log.info('MEMORY_COMPACTED %s', out)


def _project_codegraph_boot(workdir: Path, boot=None) -> dict:
    """Boot the codegraph index for a project (module-level so tests can
    stub it); best-effort — a failure is reported and logged, never raised."""
    if boot is None:
        from .codegraph_boot import boot_codegraph
        boot = boot_codegraph
    try:
        # Bounded at 120s: this runs in the POST /projects request path.
        return boot(workdir, timeout=120)
    except Exception as exc:  # noqa: BLE001 -- project creation must not fail on indexing
        logging.getLogger(__name__).warning(
            'PROJECT_CODEGRAPH_BOOT_FAILED workdir=%s: %s: %s',
            workdir, type(exc).__name__, exc)
        return {'status': 'failed', 'reason': f'{type(exc).__name__}: {exc}'}


def _frontend_dist() -> Path:
    """Where the built bundle lives.

    Resolved through a function so tests can point the mount at a throwaway
    tree instead of depending on a real `npm run build` having happened.
    """
    return Path(__file__).resolve().parents[2] / 'frontend' / 'dist'


#: One year: Vite writes content-hashed filenames under `assets/`, so a changed
#: file gets a new name and the old bytes never need revalidating.
_IMMUTABLE_ASSETS = 'public, max-age=31536000, immutable'
#: Revalidate every time. `no-cache` means "store, but check first" — the 304
#: that follows costs one round trip and keeps the entry point honest.
_REVALIDATE = 'no-cache'


def cache_control_for(path: str) -> str:
    """#363: the bundle holds two kinds of file, and they need opposite rules.

    Only `index.html` names the hashed assets, so it is the file that must not
    be cached blindly. With no `Cache-Control` at all the browser falls back to
    heuristic caching, pins yesterday's `index.html`, keeps requesting the asset
    filenames it names (which no longer exist after a rebuild) and a new build
    is invisible until the user clears site data — the exact "ui sha is stale,
    server sha is current" symptom.

    `path` arrives with OS separators: Starlette normalises through
    `os.path.normpath`, so on Windows it is `assets\\index-abc.js`.
    """
    normalised = path.replace('\\', '/').lstrip('/')
    return _IMMUTABLE_ASSETS if normalised.startswith('assets/') else _REVALIDATE


class _CachedStaticFiles(StaticFiles):
    """StaticFiles that states its cache policy instead of leaving the browser
    to guess (#363)."""

    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers['Cache-Control'] = cache_control_for(path)
        return response


def create_app(
    home: Path | None = None, token: str | None = None, allow_testclient: bool = False
) -> FastAPI:
    """Build the Starlette app: routes, static dist serving, and auth middleware."""
    home = home or config_home()
    token = token or secrets.token_urlsafe(16)
    from .mcp_config import ensure_default_mcp
    from .seed import seed_config_home

    ensure_default_mcp(home)
    seed_config_home(home)
    app = FastAPI()
    db = Database.connect(home)
    # R31: runs still marked 'running' from a previous server life can never
    # finish — give them a deterministic 'interrupted' end state at boot.
    interrupted = db.reconcile_interrupted_runs()
    if interrupted:
        logging.getLogger('codingdude.server').info(
            'RUNS_RECONCILED interrupted=%s', interrupted)
    # #148 follow-up: process rows stuck at 'running' whose pid died with a
    # previous server life get a durable 'exited (no capture)' end state too.
    orphaned = db.reconcile_dead_processes()
    if orphaned:
        logging.getLogger('codingdude.server').info(
            'PROCESSES_RECONCILED orphaned=%s', orphaned)
    channels: dict[str, RunChannel] = {}
    start_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)

    @app.on_event('startup')
    async def _start_run_janitor() -> None:
        # #148: independent worker-lifecycle watchdog (see _run_janitor).
        app.state.janitor_task = asyncio.create_task(_run_janitor(channels, db))
        # R107 (ADR #207): the memory compactor, started with the server and
        # never awaited by a request (see _run_memory_compactor).
        app.state.compactor_task = asyncio.create_task(
            _run_memory_compactor(db, home)
        )
    # Stale prompt files (run 500'd before the worker consumed them) would
    # otherwise linger forever holding full prompt text on disk. Same policy
    # for the worker stderr captures (#264): small, but unbounded growth in
    # the config home is untidy.
    for stale in (home / 'prompts').glob('*.prompt'):
        try:
            if stale.stat().st_mtime < (datetime.now(UTC).timestamp() - 86_400):
                stale.unlink()
        except OSError:
            pass
    for stale in (home / 'logs').glob('worker-*.stderr.log'):
        try:
            if stale.stat().st_mtime < (datetime.now(UTC).timestamp() - 7 * 86_400):
                stale.unlink()
        except OSError:
            pass

    def _ct_eq(candidate: str, expected: str) -> bool:
        """#250: constant-time secret compare on UTF-8 bytes — the encode()
        form needs no isascii guard (non-ASCII candidates simply mismatch)."""
        return secrets.compare_digest(candidate.encode(), expected.encode())

    def _authed(request: Request) -> bool:
        """#250: the three token transports (Bearer header, session cookie,
        query param for EventSource) share this one constant-time check —
        one implementation means no auth seam can drift from the others."""
        return (
            _ct_eq(request.headers.get('authorization', ''), f'Bearer {token}')
            or _ct_eq(request.cookies.get('cd_session', ''), token)
            or _ct_eq(request.query_params.get('token', ''), token)
        )

    def authorize(request: Request) -> None:
        """Bearer header (headless/tests), session cookie (browser login),
        or query param (EventSource) all authenticate — constant-time
        (#250: the token is a long-lived secret)."""
        if not _authed(request):
            raise HTTPException(status_code=401, detail='invalid token')
        host = request.client.host if request.client else ''
        local = ('127.0.0.1', '::1') + (('testclient',) if allow_testclient else ())
        if host not in local:
            raise HTTPException(status_code=403, detail='local only')

    def _session_cookie(response: Response) -> Response:
        response.set_cookie(
            'cd_session', token, httponly=True, samesite='lax', path='/',
            max_age=365 * 24 * 3600,
        )
        return response

    def _local_browser(request: Request) -> bool:
        """True when a browser attests this is a same-origin, local page.

        Sec-Fetch-Site (sent by all modern browsers) proves the request wasn't
        fired from another site, and the Host allowlist defeats DNS rebinding.
        Together they make a passwordless cookie grant safe on a loopback-only
        server, so the local user never has to paste a token.
        """
        site = request.headers.get('sec-fetch-site', '')
        if site not in ('same-origin', 'none'):
            return False
        host_header = request.headers.get('host', '')
        hostname = host_header.rsplit(':', 1)[0] if ':' in host_header else host_header
        allowed = {'127.0.0.1', 'localhost', '[::1]'}
        if allow_testclient:
            allowed.add('testserver')
        if hostname not in allowed:
            return False
        origin = request.headers.get('origin', '')
        if origin and origin != f'http://{host_header}':
            return False
        client = request.client.host if request.client else ''
        local = ('127.0.0.1', '::1') + (('testclient',) if allow_testclient else ())
        return client in local

    class LoginIn(BaseModel):
        password: str

    @app.get('/auth/check')
    def auth_check(request: Request) -> dict:
        cookie = request.cookies.get('cd_session', '')
        if _ct_eq(cookie, token):
            return {'ok': True}
        raise HTTPException(status_code=401, detail='not logged in')

    @app.post('/auth/local')
    def auth_local(request: Request) -> Response:
        """Passwordless session for the local user's browser (see _local_browser)."""
        if not _local_browser(request):
            raise HTTPException(status_code=403, detail='local same-origin only')
        return _session_cookie(Response(content='{"ok": true}', media_type='application/json'))

    @app.post('/login')
    def login(body: LoginIn) -> Response:
        if not _ct_eq(body.password, token):
            raise HTTPException(status_code=401, detail='wrong password')
        # The cookie holds the same secret as the bearer token: localhost-only,
        # HttpOnly so page JS can't read it, same-origin by construction.
        return _session_cookie(Response(content='{"ok": true}', media_type='application/json'))

    class SessionIn(BaseModel):
        workdir: str
        title: str | None = None

    def _validated_workdir(raw: str) -> Path:
        import re

        if re.match(r'^[A-Za-z]:(?!\\)', raw):
            raise HTTPException(
                status_code=422,
                detail=(
                    f'drive-relative path rejected: {raw!r} — a backslash is missing '
                    f'after the drive letter (did you mean {raw[0]}:\\{raw[2:]}?)'
                ),
            )
        return Path(raw).resolve()

    def _session_files(session_id: str) -> str | None:
        """The folder a session's files are in: its own copy when it has one
        (#504), else the project. None when there is no such session."""
        from .session_copies import session_folder

        workdir = db.session_workdir(session_id)
        return str(session_folder(workdir, session_id)) if workdir else None

    @app.post('/sessions')
    def create_session(body: SessionIn, _: None = Depends(authorize)) -> dict:
        resolved = _validated_workdir(body.workdir)
        if not resolved.is_dir():
            raise HTTPException(
                status_code=422,
                detail=f'no such directory: {resolved} — create it (or fix the path) first',
            )
        session_id = db.create_session(resolved, title=body.title)
        return {'session_id': session_id}

    @app.get('/sessions')
    def list_sessions(workdir: str, _: None = Depends(authorize)) -> list[dict]:
        import dataclasses

        rows = db.list_sessions(Path(workdir).resolve())
        from .session_copies import copy_info

        # #504: a session that works in its own copy says so in the chat.
        return [{**dataclasses.asdict(r), 'copy': copy_info(r.workdir, r.session_id)}
                for r in rows]

    @app.get('/sessions/{session_id}/messages')
    def session_messages(
        session_id: str, limit: int = 200, _: None = Depends(authorize)
    ) -> list[dict]:
        limit = max(1, min(limit, 2000))
        import time as _time

        from pydantic_ai.messages import ModelMessagesTypeAdapter
        from pydantic_core import ValidationError

        from .messages import decode_messages

        for attempt in range(5):
            try:
                payloads = db.load_messages(session_id, limit=limit)
                from .kickoff import split_kickoff

                out = []
                for payload in payloads:
                    messages = decode_messages([payload])
                    # R71 #263: the UI shows what the user typed — the first
                    # turn's executed kickoff prefix is agent-facing, so it
                    # is stripped here. Stored history stays faithful for
                    # the model (compaction/replay see the real prompt).
                    for m in messages:
                        for p in getattr(m, 'parts', []):
                            if (
                                getattr(p, 'part_kind', '') == 'user-prompt'
                                and isinstance(p.content, str)
                            ):
                                p.content = split_kickoff(p.content)
                    out.extend(json.loads(ModelMessagesTypeAdapter.dump_json(messages)))
                return out
            except ValidationError:
                # The worker may be mid-commit; brief retry beats a 500.
                if attempt == 4:
                    raise
                _time.sleep(0.1)
        raise AssertionError('unreachable')  # pragma: no cover

    @app.post('/sessions/{session_id}/runs')
    def start_run(session_id: str, body: RunIn, _: None = Depends(authorize)) -> dict:
        # #505: "is it still working?" and "then start one" are one step, so two
        # messages sent as a run ends cannot each start a run.
        with start_locks[session_id]:
            return _join_or_start(session_id, body)

    def _join_or_start(session_id: str, body: RunIn) -> dict:
        workdir = db.session_workdir(session_id)
        if workdir is None:
            raise HTTPException(status_code=404, detail='no such session')
        if body.message_id:
            for working in list(channels.values()):
                if working.session_id == session_id and working.take(body):
                    return {'run_id': working.run_id, 'queued': True}

        # One live worker per session: a resume/redo supersedes the previous
        # run. Two live workers interleave trace/checkpoint/DB writes and the
        # browser ends up watching a dead run's event stream. The channel
        # stays (unconsumed) so a late-attaching viewer still sees the
        # terminal RUN_CANCELLED; the SSE consumer reaps it.
        for existing in list(channels.values()):
            if existing.session_id != session_id:
                continue
            # Before the worker ends: its reaper must find a terminal event.
            existing.push({'type': 'RUN_CANCELLED'})
            if existing.worker is not None and existing.worker.poll() is None:
                existing.worker.terminate()
                try:
                    # #504: its copy may be removed next, so it must be out.
                    existing.worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    existing.worker.kill()

        # A leading '-' would make argv `--run-id -x...` parse as an unknown
        # option (argparse exit 2, worker dies before its first log line);
        # regenerate until the id is option-safe.
        run_id = secrets.token_urlsafe(8)
        while run_id.startswith('-'):
            run_id = secrets.token_urlsafe(8)
        channel = RunChannel(run_id, session_id, channels)
        channel.prompt = body.prompt
        channel.on_unread = lambda left: _start_unread(session_id, left)
        folder = _claim_folder(channel, Path(workdir))
        try:
            return _spawn_run(channel, folder, body)
        except BaseException:
            # A channel without a worker would hold the project folder forever.
            channels.pop(run_id, None)
            raise

    def _start_unread(session_id: str, left: list[RunIn]) -> None:
        """#505: messages a run ended without reading. The first starts the next
        run, the others are messages to it."""
        for body in left:
            try:
                start_run(session_id, body)
            except Exception:  # noqa: BLE001 - the screen gives the text back
                logging.getLogger('codingdude.server').exception(
                    'UNREAD_MESSAGE_NOT_STARTED session=%s text=%r', session_id, body.prompt)

    def _claim_folder(channel: RunChannel, project: Path) -> Path:
        """The folder this run works in, and its channel registered as there.

        #504: the first live run has the project folder; one that starts beside
        it gets its own copy. Deciding and registering are one step under the
        lock, so two runs started together cannot both find the folder free.
        """
        from .session_copies import drop_finished_copy, folder_for_run, folder_lock
        from .worktrees import WorktreeError

        here = os.path.normcase(str(project))
        with folder_lock:
            occupied = any(
                other.occupies == here and other.session_id != channel.session_id
                and other.live() for other in list(channels.values()))
            try:
                folder = folder_for_run(project, channel.session_id, occupied)
            except (WorktreeError, subprocess.SubprocessError, OSError) as exc:
                raise HTTPException(status_code=409, detail=(
                    'another session is working in this project, and this one '
                    f'could not get its own copy: {exc}')) from exc
            channel.occupies = here if folder == project else ''
            channels[channel.run_id] = channel

        def settle() -> None:
            with folder_lock:
                if not any(other.session_id == channel.session_id and other.live()
                           for other in list(channels.values())):
                    drop_finished_copy(project, channel.session_id)

        channel.on_exit = settle
        return folder

    def _spawn_run(channel: RunChannel, folder: Path, body: RunIn) -> dict:
        """Start the worker of a registered run in `folder`."""
        run_id, session_id = channel.run_id, channel.session_id
        # R58: stale cards are retired by the user, never automatically. A
        # pending card left by an earlier run stays visible (and answerable)
        # until they click dismiss — expiring it behind their back would hide
        # a question they may not have read yet.
        # R31: durable run record — survives a server bounce, unlike `channels`.
        # DE-6 (#300): the long-run level is part of the run record.
        db.record_run_start(run_id, session_id, pid=None, long_run=body.long_run)

        # The prompt rides on a file, not argv: Windows caps a process command
        # line at ~32k chars, and a long prompt (big editor selection) blew
        # CreateProcess up with WinError 206 → 500 on every long run.
        prompts = home / 'prompts'
        prompts.mkdir(parents=True, exist_ok=True)
        prompt_file = prompts / f'{run_id}.prompt'
        prompt_file.write_text(body.prompt, encoding='utf-8')
        cmd = [
            sys.executable, '-m', 'codingdude.worker',
            '--server', f'ws://{HOST}:{app.state.port}/runs/{run_id}/ws',
            '--session', session_id,
            '--workdir', str(folder),
            '--prompt-file', str(prompt_file),
            '--run-id', run_id,
        ]
        if body.model:
            cmd += ['--model', body.model]
        if body.yolo:
            cmd.append('--yolo')
        if body.telemetry is not None:
            # R100: the switch is per run, so the worker never has to guess
            # whether an absent flag meant "off" or "no opinion".
            cmd.append('--telemetry' if body.telemetry else '--no-telemetry')
        if body.budget is not None:
            cmd += ['--budget', str(body.budget)]
        if body.fix_loop:
            cmd.append('--fix-loop')
        if body.long_run:
            # #297 DE-3: the validated level rides to the worker; the lane
            # (sandbox + tier reporting) is the worker/engine's to manage.
            cmd += ['--long-run', body.long_run]
        if body.image_b64:
            import base64
            import uuid as _uuid

            uploads = home / 'uploads'
            uploads.mkdir(parents=True, exist_ok=True)
            data = base64.b64decode(body.image_b64)
            image_file = uploads / f'{_uuid.uuid4().hex[:8]}{_image_extension(data)}'
            image_file.write_bytes(data)
            cmd += ['--image', str(image_file)]
        # R72 #264: capture the worker's stderr per run. A pre-boot death
        # (uv trampoline failure, ImportError — live symptom: exit 1, zero
        # worker-log lines) writes ONLY to stderr, so without this file the
        # RUN_ERROR synthesized by the reaper has no cause to show. The
        # parent closes the handle after spawn; the child keeps its copy.
        stderr_logs = home / 'logs'
        stderr_logs.mkdir(parents=True, exist_ok=True)
        stderr_path = stderr_logs / f'worker-{run_id}.stderr.log'
        with stderr_path.open('wb') as stderr_fh:
            channel.worker = subprocess.Popen(  # nosec B603 - argv built here, no shell; same as pre-existing spawns
                cmd, env={**os.environ, 'CODEDUDE_WORKER_TOKEN': token},
                stderr=stderr_fh,
            )
        channel.stderr_path = stderr_path
        # R31: backfill the live pid now that the process exists.
        db.record_run_start(
            run_id, session_id, pid=channel.worker.pid, long_run=body.long_run)
        logging.getLogger('codingdude.server').info(
            'RUN_START run=%s session=%s worker_pid=%s folder=%s prompt=%r',
            run_id, session_id, channel.worker.pid, folder, body.prompt[:120])

        from .session_copies import copy_info

        return {'run_id': run_id,
                'copy': copy_info(db.session_workdir(session_id) or folder, session_id)}

    class ApprovalIn(BaseModel):
        decision: str  # 'approve' | 'pattern' | 'deny'

    @app.get('/runs/{run_id}/alive')
    def run_alive(run_id: str, _: None = Depends(authorize)) -> dict:
        """Watchdog probe (R2): is this run's worker process still running?

        Lets a reconnecting UI distinguish 'run alive, reattach the stream'
        from 'run already finished while detached'.
        """
        channel = channels.get(run_id)
        if channel is None or channel.worker is None or channel.worker.poll() is not None:
            return {'alive': False}
        # #504: the replayed stream starts after the user's words, so a screen
        # that did not send them itself needs them from here.
        return {'alive': True, 'prompt': channel.prompt}

    @app.post('/runs/{run_id}/approve')
    def approve(run_id: str, body: ApprovalIn, _: None = Depends(authorize)) -> dict:
        channel = channels.get(run_id)
        if channel is None:
            raise HTTPException(status_code=404, detail='no such run')
        if body.decision not in ('approve', 'pattern', 'deny'):
            raise HTTPException(status_code=422, detail='bad decision')
        channel.send_to_worker({'type': 'APPROVAL_RESPONSE', 'decision': body.decision})
        return {'sent': True}

    class AskIn(BaseModel):
        answers: dict

    @app.post('/runs/{run_id}/ask')
    def ask_user_response(run_id: str, body: AskIn, _: None = Depends(authorize)) -> dict:
        """Forward the user's answers to the worker's pending ask_user tool."""
        channel = channels.get(run_id)
        if channel is None:
            raise HTTPException(status_code=404, detail='no such run')
        channel.send_to_worker({'type': 'ASK_USER_RESPONSE', 'answers': body.answers})
        return {'sent': True}

    class ArtifactResponseIn(BaseModel):
        pick: str | None = None
        content: str | None = None

    @app.get('/sessions/{session_id}/processes')
    def session_processes(session_id: str, _: None = Depends(authorize)) -> list[dict]:
        """Shell processes this session spawned, newest first (R28 Phase 1)."""
        return db.list_processes(session_id)

    @app.get('/sessions/{session_id}/runs')
    def session_runs(
        session_id: str, limit: int = 20, _: None = Depends(authorize)
    ) -> list[dict]:
        """Recent runs, newest first (#77 run-output view); R31 runs table."""
        limit = max(1, min(limit, 100))
        return db.list_runs(session_id, limit=limit)

    @app.get('/sessions/{session_id}/artifacts')
    def session_artifacts(session_id: str, _: None = Depends(authorize)) -> list[dict]:
        """Living artifacts (choice cards, spec blocks), newest first (R6)."""
        from .artifacts import ArtifactStore

        return ArtifactStore(db, session_id).list()

    @app.get('/sessions/{session_id}/artifacts/events')
    def artifact_events(session_id: str, _: None = Depends(authorize)) -> StreamingResponse:
        """SSE push (R6): snapshot, then emitted/answered deltas, live."""
        from .artifacts import ArtifactStore

        def sse():
            for event in ArtifactStore(db, session_id).watch(poll_seconds=1.0):
                yield f'data: {json.dumps(event)}\n\n'

        return StreamingResponse(sse(), media_type='text/event-stream')

    def _map_absent_reason(
        workdir: str, home: Path, available: bool, detail: str,
    ) -> str:
        """Why the Map panel has nothing to show (#377, #379).

        Two different absences, because two different people have to act on
        them: a map nobody has built yet (press the button), and a machine that
        cannot build one at all (install node). Reporting the second as the
        first sends the reader to a button that cannot work — and the directory
        is named either way, because "no map yet" alone sends them looking in
        the wrong place. Since decision #107 that place is the config home, not
        the project.
        """
        if not available:
            return (
                f'there is no map to show, and nothing to build one with: {detail}'
            )
        from .floorplan import map_page

        return (
            'no map has been built for this project yet: expected '
            f'{map_page(workdir, home)}. '
            'Build one with the button below, or ask the agent to build it.'
        )

    async def _map_state(workdir: str, home: Path) -> dict:
        """The Map panel's one answer: is there a page, and can there be (#377, #379).

        One definition because three readers use it — `/map/state`, the build's
        settled reply, and its 202, which hands the panel the state to poll.

        `running` is asked of the lock rather than remembered, so a request that
        died mid-build cannot leave the panel showing a build that is not there.
        `build` is the last settled receipt from disk, which is what lets the
        panel explain a failure that finished after the request had answered.
        """
        from .floorplan import (
            available,
            lock_path,
            lock_stale,
            map_frame_page,
            read_receipt,
        )

        usable, detail = await available()
        page = map_frame_page(workdir, home)
        running = lock_path(workdir, home).exists() and not lock_stale(workdir, home)
        state = {
            'available': usable,
            'detail': detail,
            'running': running,
            'build': read_receipt(workdir, home),
        }
        if not page.is_file():
            return {
                **state,
                'built': False,
                'reason': _map_absent_reason(workdir, home, usable, detail),
                'path': None,
                'bytes': 0,
                'built_at': None,
            }
        stat = page.stat()
        return {
            **state,
            'built': True,
            'reason': '',
            'path': str(page),
            'bytes': stat.st_size,
            'built_at': datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
        }

    @app.get('/sessions/{session_id}/map/state')
    async def session_map_state(session_id: str, _: None = Depends(authorize)) -> dict:
        """Whether this project has a built map, and whether it could build one.

        The panel asks this before setting an iframe src: a sandboxed frame
        reports no load failure to its parent, so without a JSON answer the
        empty state would be a silent blank rectangle.
        """
        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        return await _map_state(workdir, home)

    @app.post('/sessions/{session_id}/map/build')
    async def session_map_build(
        session_id: str, response: Response, _: None = Depends(authorize),
    ) -> dict:
        """Scan then build this project's map, waiting a bounded time for it (#379).

        The pair settles inside `MAP_SETTLE_BUDGET_S` for every ordinary
        checkout (2.1 s scan + 1.0 s build measured on this repo at 621 files,
        against `SCAN_TIMEOUT` 120 s plus `BUILD_TIMEOUT` 180 s), so the normal
        answer is the receipt itself. A tree big enough to outlast the budget
        gets 202 and the panel polls `/map/state` — the surface it already has —
        while the build runs on; `<map dir>/build.json` is what lets that poll
        report the outcome, because the request is no longer there to carry it.

        Status is 200 whatever the build did: the reason is the payload, and a
        non-2xx would make the panel render an exception string instead of
        floorplan's own words. 202 while it runs, 409 when a build for this
        project is already running (two builds write the same paths), 404 for an
        unknown session.
        """
        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        from .floorplan import MapLocked, build_map

        # Held in a set until it finishes: an unreferenced task can be
        # garbage-collected mid-flight, and a build that vanishes at 202 would
        # leave the panel polling a lock with nothing behind it.
        task = asyncio.create_task(build_map(workdir, home))
        _map_builds.add(task)
        task.add_done_callback(_map_builds.discard)
        done, pending = await asyncio.wait({task}, timeout=MAP_SETTLE_BUDGET_S)
        if pending:
            response.status_code = 202
            return {'started': True, 'state': await _map_state(workdir, home)}
        failure = task.exception()
        if isinstance(failure, MapLocked):
            response.status_code = 409
            return {'detail': str(failure)}
        if failure is not None:
            raise failure
        return {**task.result().as_dict(), 'state': await _map_state(workdir, home)}

    @app.get('/sessions/{session_id}/map')
    async def session_map(session_id: str, _: None = Depends(authorize)) -> FileResponse:
        """The built map itself (#377), served as a file rather than a payload.

        It is one self-contained page (2.6 MB, ELK and the fonts inlined, so it
        fetches nothing and works offline). Serving it beats shipping it through
        the artifacts JSON, which is polled and would re-serialize it each time;
        this also keeps the frame's origin away from the app's own document.
        """
        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        from .floorplan import available, map_frame_page

        page = map_frame_page(workdir, home)
        if not page.is_file():
            usable, detail = await available()
            raise HTTPException(
                status_code=404,
                detail=_map_absent_reason(workdir, home, usable, detail))
        return FileResponse(
            page, media_type='text/html', headers={'cache-control': 'no-cache'}
        )

    @app.post('/artifacts/{artifact_id}/respond')
    def artifact_respond(artifact_id: str, body: ArtifactResponseIn, _: None = Depends(authorize)) -> dict:
        """Record the user's answer: a choice-card pick or an edited spec block."""
        from .artifacts import ArtifactStore

        response = (
            {'pick': body.pick} if body.pick is not None else {'content': body.content}
        )
        try:
            ArtifactStore(db, '').respond(artifact_id, response)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {'ok': True}

    @app.post('/artifacts/{artifact_id}/dismiss')
    def artifact_dismiss(artifact_id: str, _: None = Depends(authorize)) -> dict:
        """Retire a card whose run is gone (R58) — no answer, just off the list."""
        from .artifacts import ArtifactStore

        try:
            ArtifactStore(db, '').dismiss(artifact_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {'ok': True}

    @app.get('/sessions/{session_id}/plan')
    def session_plan(session_id: str, _: None = Depends(authorize)) -> dict:
        from .planning import PlanStore

        plan = PlanStore(db).latest(session_id)
        return plan or {}

    class NoteIn(BaseModel):
        content: str
        run_id: str | None = None
        offset_s: float | None = None

    class ProjectNoteIn(BaseModel):
        workdir: str
        content: str

    @app.post('/notes')
    def add_project_note(body: ProjectNoteIn, _: None = Depends(authorize)) -> dict:
        from .projectnotes import ProjectNoteStore

        note_id = ProjectNoteStore(db).add(
            str(Path(body.workdir).resolve()), body.content
        )
        return {'id': note_id}

    @app.get('/notes')
    def list_project_notes(
        workdir: str, include_resolved: bool = False,
        _: None = Depends(authorize),
    ) -> list[dict]:
        from .projectnotes import ProjectNoteStore

        return ProjectNoteStore(db).list(
            str(Path(workdir).resolve()), include_resolved=include_resolved
        )

    @app.post('/notes/{note_id}/resolve')
    def resolve_project_note(note_id: int, _: None = Depends(authorize)) -> dict:
        from .projectnotes import ProjectNoteStore

        if not ProjectNoteStore(db).resolve(note_id):
            raise HTTPException(status_code=404, detail='no such note')
        return {'resolved': True}

    @app.delete('/notes/{note_id}')
    def delete_project_note(note_id: int, _: None = Depends(authorize)) -> dict:
        from .projectnotes import ProjectNoteStore

        if not ProjectNoteStore(db).delete(note_id):
            raise HTTPException(status_code=404, detail='no such note')
        return {'deleted': True}

    class KeepIn(BaseModel):
        keep: bool

    @app.post('/sessions/{session_id}/keep')
    def keep_for_evals(session_id: str, body: KeepIn, _: None = Depends(authorize)) -> dict:
        db.set_keep_for_evals(session_id, body.keep)
        return {'ok': True}

    class RoleIn(BaseModel):
        role: str | None = None

    @app.post('/sessions/{session_id}/role')
    def set_session_role(
        session_id: str, body: RoleIn, _: None = Depends(authorize),
    ) -> dict:
        """R114: the role this session runs under (None = `main`).

        Validated against the fixed registry: a role the code does not
        implement would silently run as `main` with someone else's thinking
        level, so an unknown name is a 422 naming the registry.
        """
        from .functions import FUNCTIONS

        if body.role is not None and body.role not in FUNCTIONS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f'unknown role {body.role!r}; the fixed registry is '
                    f'{sorted(FUNCTIONS)} (functions.py)'
                ),
            )
        db.set_session_role(session_id, body.role)
        return {'ok': True, 'role': body.role}

    @app.get('/sessions/{session_id}/role')
    def get_session_role(session_id: str, _: None = Depends(authorize)) -> dict:
        return {'role': db.session_role(session_id)}

    @app.post('/sessions/{session_id}/notes')
    def add_note(session_id: str, body: NoteIn, _: None = Depends(authorize)) -> dict:
        note_id = db.add_session_note(
            session_id, body.content, run_id=body.run_id, offset_s=body.offset_s,
        )
        return {'id': note_id}

    @app.get('/sessions/{session_id}/notes')
    def session_notes(session_id: str, _: None = Depends(authorize)) -> list[dict]:
        return db.list_session_notes(session_id)

    @app.get('/sessions/{session_id}/usage')
    def session_usage(session_id: str, _: None = Depends(authorize)) -> dict:
        return db.session_usage(session_id)

    # ---- R100: per-conversation OTel recording -----------------------------
    # Both endpoints are read-only views onto the local OTel store, and both
    # reach it the only safe way: through the running viewer's JSON-RPC (see
    # codingdude.otel — the DuckDB file is never opened by this process).

    @app.get('/telemetry/status')
    def telemetry_status(_: None = Depends(authorize)) -> dict:
        """What the chat panel's trace dot reports.

        Three independent facts, because each fails differently: the config
        default, whether the OTLP receiver is accepting spans, and whether the
        viewer can answer queries. Tracing with no collector is a silent no-op
        (a BatchSpanProcessor drops spans on its own thread), so the UI has to
        be able to say that instead of implying a successful recording.
        """
        from .config import load_config
        from .otel import collector_reachable, viewer_reachable

        settings = load_config(home).telemetry
        viewer_ok, viewer_error = viewer_reachable(settings.viewer_endpoint)
        return {
            'config_enabled': settings.enabled,
            'otlp_endpoint': settings.otlp_endpoint,
            'collector_reachable': collector_reachable(settings.otlp_endpoint),
            'viewer_endpoint': settings.viewer_endpoint,
            'viewer_reachable': viewer_ok,
            'viewer_error': viewer_error,
        }

    @app.get('/sessions/{session_id}/otel/spans')
    def session_otel_spans(
        session_id: str, limit: int = 200, _: None = Depends(authorize)
    ) -> dict:
        """Spans recorded for one conversation (R100).

        A missing viewer is a *state*, not an error — the panel explains it, so
        this returns reachable=False rather than a 500 that would look like a
        CodingDude bug. The one genuine error is a session id that could reach
        the viewer's raw-SQL query method.
        """
        from .config import load_config
        from .otel import ViewerUnavailable, session_spans

        endpoint = load_config(home).telemetry.viewer_endpoint
        try:
            result = session_spans(session_id, limit=limit, endpoint=endpoint)
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f'invalid session id: {session_id!r}'
            ) from None
        except ViewerUnavailable as exc:
            return {
                'spans': [], 'truncated': False, 'reachable': False,
                'error': str(exc),
            }
        return {**result, 'reachable': True, 'error': None}

    @app.get('/sessions/{session_id}/diff')
    def session_diff(session_id: str, _: None = Depends(authorize)) -> dict:
        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        import subprocess

        # #371: a hung git must reach the panel as a message, not a 500
        # traceback — the panel renders a failed fetch through PollErrorBanner.
        try:
            result = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
                ['git', 'diff', 'HEAD'],
                cwd=workdir, capture_output=True, text=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(
                status_code=504, detail='git diff timed out after 30s'
            ) from None
        # #85: symbol-level "what changed" beside the raw diff.
        from .changesummary import changed_files, summarize
        from .impact import impact_graph

        try:
            summary = summarize(Path(workdir))
        except Exception:
            summary = []
        try:
            impact = impact_graph(Path(workdir), changed_files(Path(workdir)))
        except Exception:
            impact = {'edges': [], 'orphans': []}
        return {'diff': result.stdout, 'summary': summary, 'impact': impact}

    @app.get('/sessions/{session_id}/files')
    def session_files(session_id: str, _: None = Depends(authorize)) -> list[str]:
        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        root = Path(workdir)
        # The shared rule (#374), not a local copy: it covers `venv` as well as
        # the `.venv*` side venvs this handler used to special-case by hand.
        from .tools import ARTIFACT_KEEP, skip_parts

        out = []
        for p in sorted(root.rglob('*')):
            if skip_parts(p.relative_to(root), keep=ARTIFACT_KEEP):
                continue
            out.append(
                ('d ' if p.is_dir() else '  ') + str(p.relative_to(root)).replace('\\', '/')
            )
            if len(out) >= 500:
                break
        return out

    @app.get('/sessions/{session_id}/tree')
    def session_tree(session_id: str, _: None = Depends(authorize)) -> dict:
        """Nested file explorer tree (folders + files), Workdir-confined."""
        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        root = Path(workdir)
        # The shared rule (#374) plus build output: `skip_dir` covers SKIP_DIRS,
        # the `.venv*` side venvs and plain `venv`, which this handler used to
        # special-case by prefix while missing `venv` entirely (#255: those
        # site-packages trees made the tree fetch take ~38s).
        from .tools import ARTIFACT_KEEP, skip_dir

        tree_extras = {'dist', '.next'}

        def build(directory: Path, depth: int) -> list[dict]:
            if depth > 8:
                return []
            nodes = []
            try:
                entries = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
            except OSError:
                return []
            for entry in entries:
                if (skip_dir(entry.name) and entry.name not in ARTIFACT_KEEP) or entry.name in tree_extras:
                    continue
                rel = entry.relative_to(root).as_posix()
                if entry.is_dir():
                    nodes.append({
                        'name': entry.name, 'path': rel, 'type': 'dir',
                        'children': build(entry, depth + 1),
                    })
                else:
                    nodes.append({'name': entry.name, 'path': rel, 'type': 'file'})
                if len(nodes) > 400:
                    break
            return nodes

        return {'name': root.name, 'type': 'dir', 'path': '', 'children': build(root, 0)}

    @app.get('/sessions/{session_id}/file')
    def get_file(session_id: str, path: str, _: None = Depends(authorize)) -> dict:
        from codingdude.tools import resolve_workdir_path

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        target, error = resolve_workdir_path(workdir, path)
        if error or target is None:
            raise HTTPException(status_code=400, detail=error or 'bad path')
        if not target.is_file():
            raise HTTPException(status_code=404, detail='not found')
        try:
            text = target.read_text(encoding='utf-8', errors='replace')[:500_000]
        except OSError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            'path': path,
            'content': text,
            'is_markdown': path.lower().endswith(('.md', '.markdown')),
            'mtime': target.stat().st_mtime_ns,
        }

    @app.get('/sessions/{session_id}/callgraph')
    def session_callgraph(session_id: str, path: str, _: None = Depends(authorize)) -> dict:
        """Call graph of one workdir file — human code comprehension (#94, R42)."""
        from codingdude.tools import resolve_workdir_path

        from .callgraph import build_call_graph

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        target, error = resolve_workdir_path(workdir, path)
        if error or target is None:
            raise HTTPException(status_code=400, detail=error or 'bad path')
        try:
            return build_call_graph(target)
        except (
            SyntaxError, ValueError, FileNotFoundError, UnicodeDecodeError
        ) as exc:
            raise HTTPException(
                status_code=422, detail=f'cannot analyze {path}: {exc}'
            ) from exc

    @app.get('/sessions/{session_id}/archmap')
    def session_archmap(session_id: str, _: None = Depends(authorize)) -> dict:
        """Module-level architecture map — files as nodes, imports as edges (#101)."""
        from .callgraph import build_module_graph

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        return build_module_graph(Path(workdir))

    @app.get('/sessions/{session_id}/trust')
    def session_trust(session_id: str, path: str, _: None = Depends(authorize)) -> dict:
        """Trust-my-tests: which tests reference this file (#103, R43)."""
        from .trustreport import build_trust_report

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        target = Path(workdir) / path
        if not target.resolve().is_relative_to(Path(workdir).resolve()):
            raise HTTPException(status_code=400, detail='path escapes workdir')
        return build_trust_report(workdir, path)

    @app.get('/sessions/{session_id}/cfg')
    def session_cfg(
        session_id: str, path: str, function: str | None = None,
        _: None = Depends(authorize),
    ) -> dict:
        """Control-flow graph of one function — green reachable / red dead (#154, R46).

        With ``function`` omitted, returns the file's function list instead
        (the UI uses it to populate the picker).
        """
        import ast

        from codingdude.tools import resolve_workdir_path

        from .cfg import build_cfg

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        target, error = resolve_workdir_path(workdir, path)
        if error or target is None:
            raise HTTPException(status_code=400, detail=error or 'bad path')
        try:
            source = target.read_text(encoding='utf-8', errors='replace')
            if function is None:
                names = [
                    node.name
                    for node in ast.walk(ast.parse(source))
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                return {'path': path, 'functions': names}
            return build_cfg(source, function)
        except (
            SyntaxError, ValueError, FileNotFoundError, UnicodeDecodeError
        ) as exc:
            raise HTTPException(
                status_code=422, detail=f'cannot analyze {path}: {exc}'
            ) from exc

    @app.get('/sessions/{session_id}/structure')
    def session_structure(session_id: str, _: None = Depends(authorize)) -> dict:
        """Per-file symbol outlines — human project overview (#95, R42)."""
        from .structure import project_structure

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        return project_structure(Path(workdir))

    # ---- specialty-actions seam (#93, R41): checklists as invokable actions ----
    # Served from the bundled package data (codingdude/data/checklists) — the
    # same source `scaffold` seeds into project workdirs. Reading a repo-root
    # reference/checklists instead made both endpoints silently empty on any
    # machine without a locally seeded tree (#267: CI StopIteration — that
    # directory is runtime state, not part of the checkout).

    @app.get('/checklists')
    def list_checklists(_: None = Depends(authorize)) -> dict:
        """Distilled checklists (#92) with titles + use-when lines."""
        items = []
        for fname, md in _bundled_checklists():
            lines = md.split('\n')
            title = next((ln for ln in lines if ln.startswith('# ')), '').lstrip('# ').strip()
            title = title.removesuffix('Checklist').strip()
            use_when = next(
                (ln.removeprefix('Use when:').strip() for ln in lines
                 if ln.startswith('Use when:')), '')
            items.append({
                'name': fname.removesuffix('.md'),
                'title': title.strip(),
                'use_when': use_when,
            })
        return {'checklists': items}

    @app.get('/checklists/{name}')
    def get_checklist(name: str, _: None = Depends(authorize)) -> dict:
        for fname, md in _bundled_checklists():
            if fname.removesuffix('.md') == name:
                return {'name': name, 'markdown': md}
        raise HTTPException(status_code=404, detail=f'no such checklist: {name}')

    @app.get('/sessions/{session_id}/file_diff')
    def file_diff(session_id: str, path: str, _: None = Depends(authorize)) -> dict:
        """HEAD baseline + on-disk content for the HITL diff view (#71).

        `base` is the git HEAD version of the file ('' for new/untracked
        files); `content` is what is on disk right now (the agent's edits).
        """
        import subprocess

        from codingdude.tools import resolve_workdir_path

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        target, error = resolve_workdir_path(workdir, path)
        if error or target is None:
            raise HTTPException(status_code=400, detail=error or 'bad path')
        if not target.is_file():
            raise HTTPException(status_code=404, detail='not found')
        try:
            proc = subprocess.run(
                ['git', 'show', f'HEAD:{path}'],
                cwd=workdir, capture_output=True, timeout=10,
            )
            base = proc.stdout.decode('utf-8', errors='replace') if proc.returncode == 0 else ''
        except (OSError, subprocess.TimeoutExpired):
            base = ''
        try:
            content = target.read_text(encoding='utf-8', errors='replace')[:500_000]
        except OSError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {'path': path, 'base': base, 'content': content}

    @app.get('/sessions/{session_id}/renders')
    def session_renders(session_id: str, _: None = Depends(authorize)) -> dict:
        """Image files in the Workdir, newest first (screenshots, previews)."""
        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        session_start = 0
        for info in db.list_sessions(Path(workdir)):
            if info.session_id == session_id:
                try:
                    session_start = int(datetime.fromisoformat(info.created_at).timestamp())
                except ValueError:
                    session_start = 0
                break
        root = Path(_session_files(session_id) or workdir)
        exts = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg'}
        # An artifact scan: the shared rule (#374) with `.scratch` kept, since
        # that is where a run writes its screenshots.
        from .tools import ARTIFACT_KEEP, skip_parts

        rendered: list[tuple[int, dict]] = []
        for p in sorted(root.rglob('*')):
            if not p.is_file() or p.suffix.lower() not in exts:
                continue
            if skip_parts(p.relative_to(root), keep=ARTIFACT_KEEP):
                continue
            st = p.stat()
            rendered.append((
                int(st.st_mtime),
                {
                    'path': p.relative_to(root).as_posix(),
                    'name': p.name,
                    'bytes': st.st_size,
                    'mtime': int(st.st_mtime),
                },
            ))
        rendered.sort(key=lambda entry: entry[0], reverse=True)
        # DB-persisted captures (R1) add provenance and survive workdir moves;
        # rows whose file is gone are dropped (nothing to serve).
        by_path = {entry['path']: dict(entry) for _mtime, entry in rendered}
        for rec in db.list_renders(session_id):
            if rec['path'] in by_path:
                by_path[rec['path']]['captured_at'] = rec['captured_at']
        return {
            'session_start': session_start,
            'renders': list(by_path.values())[:300],
        }

    @app.get('/sessions/{session_id}/render')
    def session_render(session_id: str, path: str, _: None = Depends(authorize)) -> Response:
        """Serve one rendered image (Workdir-confined)."""
        from codingdude.tools import resolve_workdir_path

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        target, error = resolve_workdir_path(workdir, path)
        if error or target is None:
            raise HTTPException(status_code=400, detail=error or 'bad path')
        if not target.is_file():
            raise HTTPException(status_code=404, detail='not found')
        media = {
            '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
            '.webp': 'image/webp', '.gif': 'image/gif', '.svg': 'image/svg+xml',
        }.get(target.suffix.lower(), 'application/octet-stream')
        return Response(content=target.read_bytes(), media_type=media)

    class FileSaveIn(BaseModel):
        path: str
        content: str
        expected_mtime: int | None = None  # staleness guard: st_mtime_ns at read time

    @app.put('/sessions/{session_id}/file')
    def save_file(session_id: str, body: FileSaveIn, _: None = Depends(authorize)) -> dict:
        from codingdude.tools import _atomic_write, resolve_workdir_path

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        target, error = resolve_workdir_path(workdir, body.path)
        if error or target is None:
            raise HTTPException(status_code=400, detail=error or 'bad path')
        # Same staleness rail as the agent's edit tools: if the file changed
        # since the editor read it (agent wrote it mid-edit), refuse instead
        # of silently clobbering.
        if (
            body.expected_mtime is not None and target.exists()
            and target.stat().st_mtime_ns != body.expected_mtime
        ):
            raise HTTPException(
                status_code=409,
                detail=f'{body.path} changed on disk since it was read; '
                       'reload it and re-apply your edit.',
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(target, body.content)
        return {'saved': body.path, 'bytes': len(body.content),
                'mtime': target.stat().st_mtime_ns}

    class ProjectIn(BaseModel):
        name: str
        workdir: str

    @app.get('/projects')
    def get_projects(_: None = Depends(authorize)) -> list[dict]:
        return db.list_projects()

    @app.post('/projects')
    def add_project(body: ProjectIn, _: None = Depends(authorize)) -> dict:
        workdir = str(_validated_workdir(body.workdir))
        if not Path(workdir).is_dir():
            raise HTTPException(
                status_code=422,
                detail=f'no such directory: {workdir} — create it (or fix the path) first',
            )
        for p in db.list_projects():
            if p['workdir'] == workdir:
                raise HTTPException(status_code=409, detail='a project with this workdir already exists')
        pid = db.create_project(body.name, Path(workdir))
        # Project creation IS setup time: the base structure and the codegraph
        # index must exist before the first run, and failures must be visible
        # in the response (they used to be silent — live symptom: a fresh
        # project with no reference/ and no index).
        from .scaffold import ensure_project_scaffold

        wd = Path(workdir)
        scaffold = ensure_project_scaffold(wd)
        codegraph = _project_codegraph_boot(wd)
        return {
            'id': pid, 'name': body.name, 'workdir': workdir,
            'scaffold': scaffold, 'codegraph': codegraph,
        }

    @app.delete('/projects/{project_id}')
    def remove_project(project_id: int, _: None = Depends(authorize)) -> dict:
        return {'deleted': db.delete_project(project_id)}

    # ---- first-class planning data (R4): roadmap, tickets, decisions ----

    def _workdir_or_404(workdir: str) -> str:
        resolved = str(Path(workdir).resolve())
        if not Path(resolved).is_dir():
            raise HTTPException(status_code=404, detail='no such workdir')
        return resolved

    class RoadmapIn(BaseModel):
        title: str
        body: str = ''
        status: str | None = None  # update only

    @app.get('/planning')
    def get_planning(workdir: str, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore, parse_roadmap_md

        store = RoadmapStore(db)
        resolved = _workdir_or_404(workdir)
        md = Path(resolved) / 'ROADMAP.md'
        # ROADMAP.md is canonical and always live - serve it directly when present.
        roadmap = parse_roadmap_md(md) if md.is_file() else store.list_roadmap(resolved)
        return {
            'roadmap': roadmap,
            'tickets': store.list_tickets(resolved),
            'decisions': store.list_decisions(resolved),
            'prds': store.list_prds(resolved),
            'designs': store.list_designs(resolved),
        }

    @app.post('/planning/roadmap')
    def add_roadmap_item(workdir: str, body: RoadmapIn, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore, parse_roadmap_md, upsert_roadmap_md

        resolved = _workdir_or_404(workdir)
        md = Path(resolved) / 'ROADMAP.md'
        if md.is_file():
            upsert_roadmap_md(md, None, title=body.title, body=body.body,
                              status=body.status)
            rid = parse_roadmap_md(md)[-1]['id']
            RoadmapStore(db)._mirror_create(resolved, 'roadmap', rid,
                                            body.title, body.body)
            return {'id': rid}
        item_id = RoadmapStore(db).create_roadmap_item(resolved, body.title, body.body)
        return {'id': item_id}

    class RoadmapUpdate(BaseModel):
        status: str
        body: str | None = None

    @app.put('/planning/roadmap/{item_id}')
    def change_roadmap_item(item_id: str, workdir: str, body: RoadmapUpdate,
                            _: None = Depends(authorize)) -> dict:
        from .roadmap import ROADMAP_STATUSES, RoadmapStore, upsert_roadmap_md

        if body.status not in ROADMAP_STATUSES:
            raise HTTPException(status_code=422, detail='bad status')
        resolved = _workdir_or_404(workdir)
        md = Path(resolved) / 'ROADMAP.md'
        if md.is_file() and item_id.startswith('R'):
            try:
                upsert_roadmap_md(md, item_id, status=body.status, body=body.body)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail='no such roadmap item') from exc
            if body.status == 'done':
                RoadmapStore(db)._mirror_close(resolved, 'roadmap', item_id)
            return {'updated': item_id}
        fields: dict = {'status': body.status}
        if body.body is not None:
            fields['body'] = body.body
        try:
            numeric_id = int(item_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail='no such roadmap item') from exc
        changed = RoadmapStore(db).update_roadmap_item(resolved, numeric_id, **fields)
        if not changed:
            raise HTTPException(status_code=404, detail='no such roadmap item')
        return {'updated': item_id}

    @app.delete('/planning/roadmap/{item_id}')
    def remove_roadmap_item(item_id: str, workdir: str, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        try:
            numeric_id = int(item_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail='no such roadmap item') from exc
        return {'deleted': RoadmapStore(db).delete_roadmap_item(
            _workdir_or_404(workdir), numeric_id)}

    class TicketIn(BaseModel):
        title: str
        body: str = ''
        blocked_by: str | None = None
        status: str | None = None  # update only

    @app.post('/planning/tickets')
    def add_ticket(workdir: str, body: TicketIn, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        ticket_id = RoadmapStore(db).create_ticket(
            _workdir_or_404(workdir), body.title, body.body, body.blocked_by
        )
        return {'id': ticket_id}

    class TicketUpdate(BaseModel):
        status: str
        body: str | None = None
        #: The user has read what the evaluator said and closes it anyway.
        override: bool = False

    @app.put('/planning/tickets/{ticket_id}')
    def change_ticket(ticket_id: int, workdir: str, body: TicketUpdate,
                      _: None = Depends(authorize)) -> dict:
        from .roadmap import TICKET_STATUSES, RoadmapStore

        if body.status not in TICKET_STATUSES:
            raise HTTPException(status_code=422, detail='bad status')
        fields: dict = {'status': body.status}
        if body.body is not None:
            fields['body'] = body.body
        wd = _workdir_or_404(workdir)
        if body.status == 'done':
            from .execution import ExecutionStore

            attempts = ExecutionStore(db, wd)
            # A ticket nobody claimed is the user's own to tick off.
            why = (attempts.close_objection(ticket_id)
                   if attempts.resume_state(ticket_id) else None)
            if why and not body.override:
                raise HTTPException(status_code=409, detail=why)
            if why:
                attempts.record_override(ticket_id, 'the Planning panel')
        changed = RoadmapStore(db).update_ticket(wd, ticket_id, **fields)
        if not changed:
            raise HTTPException(status_code=404, detail='no such ticket')
        return {'updated': ticket_id}

    @app.delete('/planning/tickets/{ticket_id}')
    def remove_ticket(ticket_id: int, workdir: str, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        return {'deleted': RoadmapStore(db).delete_ticket(_workdir_or_404(workdir), ticket_id)}

    class DecisionIn(BaseModel):
        title: str
        body: str = ''

    @app.post('/planning/decisions')
    def add_decision(workdir: str, body: DecisionIn, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        decision_id = RoadmapStore(db).create_decision(_workdir_or_404(workdir), body.title, body.body)
        return {'id': decision_id}

    class DecisionUpdate(BaseModel):
        body: str

    @app.put('/planning/decisions/{decision_id}')
    def change_decision(decision_id: int, workdir: str, body: DecisionUpdate,
                        _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        changed = RoadmapStore(db).update_decision(
            _workdir_or_404(workdir), decision_id, body=body.body
        )
        if not changed:
            raise HTTPException(status_code=404, detail='no such decision')
        return {'updated': decision_id}

    @app.delete('/planning/decisions/{decision_id}')
    def remove_decision(decision_id: int, workdir: str, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        return {'deleted': RoadmapStore(db).delete_decision(_workdir_or_404(workdir), decision_id)}

    # ---- PRDs and tech designs (general development docs) ----

    class PrdIn(BaseModel):
        title: str
        body: str = ''
        status: str = 'draft'

    @app.post('/planning/prds')
    def add_prd(workdir: str, body: PrdIn, _: None = Depends(authorize)) -> dict:
        from .roadmap import PRD_STATUSES, RoadmapStore

        if body.status not in PRD_STATUSES:
            raise HTTPException(status_code=422, detail='bad status')
        prd_id = RoadmapStore(db).create_prd(
            _workdir_or_404(workdir), body.title, body.body, status=body.status)
        return {'id': prd_id}

    class PrdUpdate(BaseModel):
        status: str | None = None
        body: str | None = None

    @app.put('/planning/prds/{prd_id}')
    def change_prd(prd_id: int, workdir: str, body: PrdUpdate,
                   _: None = Depends(authorize)) -> dict:
        from .roadmap import PRD_STATUSES, RoadmapStore

        fields: dict = {}
        if body.status is not None:
            if body.status not in PRD_STATUSES:
                raise HTTPException(status_code=422, detail='bad status')
            fields['status'] = body.status
        if body.body is not None:
            fields['body'] = body.body
        if not fields:
            raise HTTPException(status_code=422, detail='nothing to update')
        changed = RoadmapStore(db).update_prd(_workdir_or_404(workdir), prd_id, **fields)
        if not changed:
            raise HTTPException(status_code=404, detail='no such PRD')
        return {'updated': prd_id}

    @app.delete('/planning/prds/{prd_id}')
    def remove_prd(prd_id: int, workdir: str, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        if not RoadmapStore(db).delete_prd(_workdir_or_404(workdir), prd_id):
            raise HTTPException(status_code=404, detail='no such PRD')
        return {'deleted': True}

    class DesignIn(BaseModel):
        title: str
        body: str = ''
        prd_id: int | None = None
        status: str = 'draft'

    @app.post('/planning/designs')
    def add_design(workdir: str, body: DesignIn, _: None = Depends(authorize)) -> dict:
        from .roadmap import DESIGN_STATUSES, RoadmapStore

        if body.status not in DESIGN_STATUSES:
            raise HTTPException(status_code=422, detail='bad status')
        design_id = RoadmapStore(db).create_design(
            _workdir_or_404(workdir), body.title, body.body,
            prd_id=body.prd_id, status=body.status)
        return {'id': design_id}

    class DesignUpdate(BaseModel):
        status: str | None = None
        body: str | None = None
        prd_id: int | None = None

    @app.put('/planning/designs/{design_id}')
    def change_design(design_id: int, workdir: str, body: DesignUpdate,
                      _: None = Depends(authorize)) -> dict:
        from .roadmap import DESIGN_STATUSES, RoadmapStore

        fields: dict = {}
        if body.status is not None:
            if body.status not in DESIGN_STATUSES:
                raise HTTPException(status_code=422, detail='bad status')
            fields['status'] = body.status
        if body.body is not None:
            fields['body'] = body.body
        if body.prd_id is not None:
            fields['prd_id'] = body.prd_id
        if not fields:
            raise HTTPException(status_code=422, detail='nothing to update')
        changed = RoadmapStore(db).update_design(
            _workdir_or_404(workdir), design_id, **fields)
        if not changed:
            raise HTTPException(status_code=404, detail='no such design')
        return {'updated': design_id}

    @app.delete('/planning/designs/{design_id}')
    def remove_design(design_id: int, workdir: str, _: None = Depends(authorize)) -> dict:
        from .roadmap import RoadmapStore

        if not RoadmapStore(db).delete_design(_workdir_or_404(workdir), design_id):
            raise HTTPException(status_code=404, detail='no such design')
        return {'deleted': True}


    @app.post('/sessions/{session_id}/review')
    async def run_review(session_id: str, _: None = Depends(authorize)) -> dict:
        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        # ADR-0002: agent runs never execute in the server process — the
        # review runs in a short-lived worker subprocess (--review mode)
        # and reports its findings on stdout.
        from .tools import run_captured

        cap = await run_captured(
            [sys.executable, '-m', 'codingdude.worker', '--review', session_id],
            cwd=Path('.'), timeout=600)
        if cap is None or cap.code != 0:
            raise HTTPException(
                status_code=502,
                detail=f'review worker failed: {(cap.stderr if cap else "timed out")[:400]}',
            )
        return json.loads(cap.stdout)

    @app.get('/sessions/{session_id}/checkpoints')
    def list_checkpoints(session_id: str, _: None = Depends(authorize)) -> list[dict]:
        from .checkpoints import CheckpointStore

        return CheckpointStore(home).list_checkpoints(session_id)

    class RestoreIn(BaseModel):
        path: str | None = None  # None → restore the whole checkpoint

    @app.post('/checkpoints/{session_id}/{cp_id}/restore')
    def restore_checkpoint(session_id: str, cp_id: str, body: RestoreIn,
                           _: None = Depends(authorize)) -> dict:
        from .checkpoints import CheckpointStore

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        store = CheckpointStore(home)
        try:
            if body.path:
                return store.restore_file(session_id, cp_id, body.path, Path(workdir))
            return store.restore_checkpoint(session_id, cp_id, Path(workdir))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post('/checkpoints/{session_id}/{cp_id}/rewind')
    def rewind_checkpoint(session_id: str, cp_id: str, _: None = Depends(authorize)) -> dict:
        from .checkpoints import CheckpointStore

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        return CheckpointStore(home).rewind_to(session_id, cp_id, Path(workdir))

    @app.get('/runs/active')
    def active_runs(_: None = Depends(authorize)) -> list[dict]:
        out = []
        for run_id, ch in list(channels.items()):
            # Terminal already delivered: the worker may still be draining
            # its post-run tail (memory extraction), but the run is over —
            # listing it makes the UI show a stop button after 'finished'.
            if ch.live():
                out.append({'run_id': run_id, 'session_id': ch.session_id,
                            'waiting': ch.waiting})
        return out

    @app.get('/sessions/{session_id}/trace')
    def session_trace(session_id: str, limit: int = 50, _: None = Depends(authorize)) -> list[dict]:
        """Replayable run trace: the last `limit` traced events (default 50)."""
        limit = max(1, min(limit, _TRACE_TAIL_MAX_LIMIT))
        trace_file = home / 'traces' / f'{session_id}.jsonl'
        if not trace_file.exists():
            return []
        out = []
        for line in _trace_tail_lines(trace_file, limit):
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    @app.get('/sessions/{session_id}/standards')
    def session_standards(session_id: str, _: None = Depends(authorize)) -> dict:
        """The active engineering methodology: directive layers + review checklist."""
        from codingdude.directives import build_directive_layers
        from codingdude.prompts import load_prompt

        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        return {
            'layers': build_directive_layers(home, Path(workdir)),
            'review_checklist': load_prompt('review'),
        }

    # ---- self-hosted configuration: directives + skills editable in the UI ----

    @app.get('/directives')
    def get_directives(_: None = Depends(authorize)) -> dict:
        path = home / 'DIRECTIVES.md'
        content = path.read_text(encoding='utf-8') if path.exists() else ''
        return {'content': content, 'path': str(path)}

    @app.put('/directives')
    def put_directives(body: dict, _: None = Depends(authorize)) -> dict:
        path = home / 'DIRECTIVES.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body.get('content', ''), encoding='utf-8')
        return {'saved': str(path)}

    @app.get('/skills/detail')
    def get_skills_detail(_: None = Depends(authorize)) -> list[dict]:
        from codingdude.skills import SkillRegistry

        registry = SkillRegistry(home)
        return registry.detail()

    @app.put('/skills/detail/{name}')
    def put_skill(name: str, body: dict, _: None = Depends(authorize)) -> dict:
        from codingdude.skills import SkillRegistry

        registry = SkillRegistry(home)
        saved_to = registry.save(name, body.get('description', ''), body.get('body', ''))
        return {'saved': saved_to}

    @app.delete('/skills/detail/{name}')
    def delete_skill(name: str, _: None = Depends(authorize)) -> dict:
        from codingdude.skills import SkillRegistry

        registry = SkillRegistry(home)
        if not registry.delete(name):
            raise HTTPException(status_code=404, detail='no such skill')
        return {'deleted': name}


    class MemoryIn(BaseModel):
        content: str
        scope: str = 'workdir'

    @app.get('/memory')
    def get_memory(_: None = Depends(authorize)) -> list[dict]:
        from .memory import MemoryStore

        return MemoryStore(db).all_entries()

    @app.post('/memory')
    def add_memory(body: MemoryIn, _: None = Depends(authorize)) -> dict:
        from .memory import MemoryStore

        entry_id = MemoryStore(db).add(body.content, scope=body.scope)
        return {'id': entry_id}

    @app.delete('/memory/{entry_id}')
    def delete_memory(entry_id: int, _: None = Depends(authorize)) -> dict:
        from .memory import MemoryStore

        return {'deleted': MemoryStore(db).delete_id(entry_id)}

    @app.get('/mcp')
    def get_mcp(session_id: str, _: None = Depends(authorize)) -> list[dict]:
        from .mcp_config import list_mcp_servers

        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        return list_mcp_servers(home, Path(workdir))

    class McpToggleIn(BaseModel):
        disabled: bool

    @app.post('/mcp/{name}/toggle')
    def toggle_mcp(name: str, body: McpToggleIn, session_id: str, _: None = Depends(authorize)) -> dict:
        from .mcp_config import set_mcp_disabled

        workdir = db.session_workdir(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        if not set_mcp_disabled(home, Path(workdir), name, body.disabled):
            raise HTTPException(status_code=404, detail='no such server')
        return {'name': name, 'disabled': body.disabled}

    @app.delete('/runs/{run_id}')
    def cancel_run(run_id: str, _: None = Depends(authorize)) -> dict:
        channel = channels.get(run_id)
        if channel is None:
            raise HTTPException(status_code=404, detail='no such run')
        worker_pid = channel.worker.pid if channel.worker else None
        alive = channel.worker is not None and channel.worker.poll() is None
        logging.getLogger('codingdude.server').warning(
            'STOP_REQUESTED run=%s worker_pid=%s alive=%s', run_id, worker_pid, alive)
        channel.close()
        if channel.worker and channel.worker.poll() is None:
            channel.worker.terminate()
        channel.push({'type': 'RUN_CANCELLED'})
        return {'cancelled': run_id}

    @app.get('/runs/{run_id}/events')
    async def run_events(
        run_id: str, request: Request
    ) -> StreamingResponse:
        # Same auth as authorize (Bearer header, cookie, or query token —
        # EventSource can't set headers, hence the query transport).
        if not _authed(request):
            raise HTTPException(status_code=401, detail='invalid token')
        host = request.client.host if request.client else ''
        local = ('127.0.0.1', '::1') + (('testclient',) if allow_testclient else ())
        if host not in local:
            raise HTTPException(status_code=403, detail='local only')
        channel = channels.get(run_id)
        if channel is None:
            raise HTTPException(status_code=404, detail='no such run')
        return StreamingResponse(
            channel.sse(), media_type='text/event-stream'
        )

    @app.websocket('/runs/{run_id}/ws')
    async def run_ws(
        ws: WebSocket, run_id: str, ws_token: str = Query('', alias='token')
    ):
        host = ws.client.host if ws.client else ''
        local = ('127.0.0.1', '::1') + (('testclient',) if allow_testclient else ())
        log = logging.getLogger('codingdude.server')
        if not _ct_eq(ws_token, token) or host not in local:
            # #369: both close-without-accept paths were invisible, so a worker
            # that never got a channel looked exactly like one that never booted.
            log.warning(
                'WORKER_WS_REJECTED run=%s code=4401 reason=bad-token-or-remote-host host=%s',
                run_id, host or '?')
            await ws.close(code=4401)
            return
        await ws.accept()
        channel = channels.get(run_id)
        if channel is None:
            log.warning('WORKER_WS_REJECTED run=%s code=4404 reason=unknown-run', run_id)
            await ws.close(code=4404)
            return
        channel.boot_seen = True  # #148: worker reached the server
        channel.loop = asyncio.get_running_loop()

        async def forward_inbox():
            while True:
                msg = await channel.inbox.get()
                await ws.send_text(json.dumps(msg))

        inbox_task = asyncio.create_task(forward_inbox())
        try:
            while True:
                raw = await ws.receive_text()
                channel.push(json.loads(raw))
        except WebSocketDisconnect as exc:
            # #369: this catch used to be `pass`, so server.log held no ws-close
            # line in its entire history and every reaper story about a dead
            # worker was guesswork. terminal_seen is the field that separates
            # "closed after finishing" from "closed mid-run"; 1011 is what
            # uvicorn sends when its keepalive ping goes unanswered.
            note = (' hint=1011-uvicorn-keepalive-ping-timeout'
                    if exc.code == 1011 else '')
            log.warning(
                'WORKER_WS_CLOSED run=%s code=%s reason=%r terminal_seen=%s%s',
                run_id, exc.code, exc.reason or '', channel.saw_terminal(), note)
        finally:
            inbox_task.cancel()
            # R31: the worker closing its ws is the only worker-lifecycle
            # signal the server gets. Watch the process until it exits, log
            # it, and if it died without a terminal event, synthesize one so
            # no consumer waits on a dead run. Then reap the channel.
            # #148: pass db so the runs row gets its terminal status here;
            # the janitor covers workers that never connected.
            asyncio.create_task(_reap_worker(channel, db))

    @app.get('/models')
    def list_models(_: None = Depends(authorize)) -> dict:
        """The configured model lineup, for the UI's model selector."""
        from .config import KNOWN_PROVIDERS, load_config

        cfg = load_config(home)
        return {
            'default': 'main',
            # #212: configured custom providers are valid runtime choices too
            'provider_prefixes': sorted(set(KNOWN_PROVIDERS) | set(cfg.providers)),
            'models': {
                'main': cfg.models.main,
                'subagent': cfg.models.subagent,
                'fallback': cfg.models.fallback,
                'vision': cfg.models.vision,
            },
        }

    # ---- user-managed LLM configuration (R50, #208) ----

    @app.get('/config/models')
    def get_config_models(_: None = Depends(authorize)) -> dict:
        """Full lineup + provider key presence; secret values are never echoed."""
        from .config import load_config, models_payload

        return models_payload(load_config(home))

    class ConfigModelsIn(BaseModel):
        models: dict | None = None
        providers: dict | None = None

    @app.put('/config/models')
    def put_config_models(body: ConfigModelsIn, _: None = Depends(authorize)) -> dict:
        from .config import load_config, models_payload, save_models, save_provider_keys

        saved: dict = {}
        try:
            if body.providers is not None:
                saved['providers'] = save_provider_keys(home, body.providers)
            if body.models is not None:
                saved.update(save_models(home, body.models))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {'saved': saved, 'effective': models_payload(load_config(home))}

    @app.get('/config/verify')
    def get_config_verify(
        provider: str | None = None, _: None = Depends(authorize),
    ) -> dict:
        """Auth smoke for every configured provider, or the one named (catches
        a clobbered key here instead of at the next run). Never returns key
        values."""
        from .config import load_config, verify_provider_keys

        return {'providers': verify_provider_keys(
            load_config(home), only=provider)}

    @app.get('/config/local-servers')
    def get_config_local_servers(_: None = Depends(authorize)) -> dict:
        """Model servers running on this computer that are not connected yet."""
        from .config import load_config
        from .model_catalog import find_local_servers

        return {'servers': find_local_servers(load_config(home))}

    @app.get('/config/provider-models')
    def get_config_provider_models(_: None = Depends(authorize)) -> dict:
        """Reachable-model ids per configured provider (#321 lineup picker).
        Read-only live catalog fetch; never returns key values."""
        from .config import list_provider_models, load_config

        return {'providers': list_provider_models(load_config(home))}

    class ExecIn(BaseModel):
        command: str

    @app.post('/sessions/{session_id}/exec')
    async def session_exec(session_id: str, body: ExecIn, _: None = Depends(authorize)) -> dict:
        """Run a shell command in the Workdir and return the output (Terminal panel)."""
        from .tools import run_captured, shell_argv

        workdir = _session_files(session_id)
        if not workdir:
            raise HTTPException(status_code=404, detail='no such session')
        cap = await run_captured(
            shell_argv(body.command), cwd=Path(workdir), timeout=120)
        if cap is None:
            return {'exit': -1, 'output': 'timed out'}
        return {'exit': cap.code, 'output': cap.combined[:8000]}

    @app.get('/health')
    def health() -> dict:
        head = _git_sha()
        return {
            'ok': True,
            'version': __version__,
            'git_sha': head,
            'started_at': _STARTED_AT,
            # DE-6 (#300): the active long-run level, so the operator can
            # see the mode a live run is in.
            'long_run_level': db.newest_running_long_run(),
            # #382: the served bundle's own stamp — `stale` when it names a
            # commit other than the one this process is running.
            'ui': _ui_stamp(head),
        }

    @app.middleware('http')
    async def strip_api_prefix(request, call_next):
        """The built frontend calls /api/... (its dev-proxy convention);
        rewrite to the real routes when FastAPI serves it directly.

        #239: unhandled handler exceptions also get a REQUEST_FAILED ERROR
        record with the traceback on the server logger — uvicorn prints them
        to stdout only, which is lost once the launching console is gone.
        (Exceptions raised while a streaming response body is being sent
        occur after this middleware has returned and are not captured.)
        """
        try:
            if request.url.path.startswith('/api/'):
                request.scope['path'] = request.url.path[len('/api'):]
            return await call_next(request)
        except Exception:
            logging.getLogger('codingdude.server').exception(
                'REQUEST_FAILED %s %s', request.method, request.url.path)
            raise

    # Serve the built frontend when it exists (single-command deployment).
    dist = _frontend_dist()
    if dist.exists():
        app.mount('/', _CachedStaticFiles(directory=dist, html=True), name='ui')

    app.state.token = token
    app.state.db = db
    app.state.channels = channels
    app.state.port = 8000  # overwritten by serve() with the real bind port
    return app


def load_or_create_token(home: Path | None = None) -> str:
    """Stable token: generated once, stored next to the config, reused across
    restarts so workers and already-logged-in browsers never re-authenticate."""
    path = (home or config_home()) / 'server-token'
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        existing = path.read_text(encoding='utf-8').strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(16)
    path.write_text(token, encoding='utf-8')
    return token


def configure_file_logging(log_dir: Path) -> logging.Handler:
    """#239: attach a logs/server.log handler to the root logger so server
    records (including REQUEST_FAILED tracebacks) survive the console.

    Returns the handler so callers/tests can detach it.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_dir / 'server.log', encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    return handler


def serve(host: str = HOST, port: int = 8765) -> None:
    """Run the uvicorn server on the given host/port (foreground)."""
    import uvicorn

    token = load_or_create_token()
    app = create_app(token=token)
    app.state.port = port
    # Lifecycle diagnostics (R31) must land somewhere readable even when the
    # console that launched the server is gone.
    configure_file_logging(config_home() / 'logs')
    logging.getLogger(__name__).info('codingdude server on http://%s:%s', host, port)
    print(f'codingdude server on http://{host}:{port} token={token}')
    # #369: pin the worker-socket keepalive instead of inheriting uvicorn's
    # defaults. 20s interval + 20s timeout means a worker whose event loop
    # stalls >40s silently loses its channel; the numbers belong here, declared,
    # not in a framework's default.
    uvicorn.run(app, host=host, port=port, log_level='warning',
                ws_ping_interval=20.0, ws_ping_timeout=20.0)


if __name__ == '__main__':
    serve()
