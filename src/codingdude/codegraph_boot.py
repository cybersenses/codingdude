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
"""Codegraph auto-bootstrap: make sure the workdir has a codegraph index
before a run starts, so the agent never has a broken navigation tool.

Best-effort: any failure is swallowed (returned as None) — a missing index
must never block a run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .tools import skip_dir

# LocalAppData is the standard install location on Windows; resolve it from
# the user's home directory so no user-specific path is baked into the source.
_FALLBACK_CMD = (
    Path.home() / 'AppData' / 'Local' / 'codegraph' / 'current' / 'bin' / 'codegraph.CMD'
)


# Not project source for a staleness scan. On top of the shared directory rule
# (tools.skip_dir) — before #374 this was a private bare-name set, so a
# `.venv-verify/` file newer than the index reported the graph stale and
# triggered a needless re-index.
_INDEX_EXTRAS = {'.codegraph', '.codingdude', 'dist'}


def _index_root(workdir: Path) -> Path | None:
    """The directory holding the index that serves `workdir` (#459).

    codegraph resolves a project by walking up from the working directory to
    the nearest `.codegraph`, so a workdir under an indexed parent is served by
    the PARENT's index — `G:\\ZAI_Provisional_Tax_Project\\.codegraph` serves
    `protax`, whose own `.codegraph` does not exist. Reading only
    `workdir/.codegraph` made boot conclude "no index", which is how a session
    ended up initialising a duplicate nested index and never refreshing the one
    actually in use.

    The workdir's own `.codegraph` counts when non-empty; an ANCESTOR's must
    hold `codegraph.db`. `~/.codegraph` is the CLI's *global* state —
    `daemons/`, `telemetry-queue.jsonl`, `update-check.json`, `beta-signup.json`
    on this machine — and contains no database, so "any ancestor with a
    `.codegraph`" would bind every un-indexed project on the machine to the
    user's home directory. Both real indexes here (the harness and protax's
    parent) hold `codegraph.db`.

    Nearest ancestor wins, workdir first; None when nothing up the tree is
    indexed. One existence check per ancestor — no traversal.
    """
    workdir = Path(workdir)
    own = workdir / '.codegraph'
    try:
        if own.exists() and any(own.iterdir()):
            return workdir
    except OSError:
        pass  # unreadable: fall through to the ancestors
    for candidate in workdir.parents:
        try:
            if (candidate / '.codegraph' / 'codegraph.db').exists():
                return candidate
        except OSError:
            continue
    return None


def index_is_stale(workdir: Path) -> bool:
    """#203: is the codegraph index older than the newest source file?

    A wedged/long-lived daemon keeps serving whatever index it booted with;
    if any project source file is newer than the newest index file, the
    graph is stale and the index should be refreshed before the agent
    navigates with it. Cheap directory scan, no subprocess.

    #459: the index consulted is the one at `_index_root(workdir)`, which may
    be an ancestor — that is the index the server actually reads. The scan
    itself stays on the workdir tree: that is where edits happen, and an
    ancestor's tree has no natural bound.
    """
    root = _index_root(workdir)
    if root is None:
        return False  # missing/empty is boot_codegraph's problem, not staleness
    index_dir = root / '.codegraph'
    try:
        index_newest = max(f.stat().st_mtime for f in index_dir.rglob('*') if f.is_file())
    except (OSError, ValueError):
        return True  # unreadable index — assume stale so boot re-inits
    workdir = Path(workdir)
    for dirpath, dirnames, filenames in os.walk(workdir):
        dirnames[:] = [
            d for d in dirnames if not skip_dir(d) and d not in _INDEX_EXTRAS
        ]
        for name in filenames:
            if not name.endswith(('.py', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs', '.go', '.rs', '.java', '.rb', '.php', '.cs', '.c', '.cpp', '.h')):
                continue
            try:
                if os.stat(os.path.join(dirpath, name)).st_mtime > index_newest:
                    return True
            except OSError:
                continue
    return False


def find_codegraph_cli() -> str | None:
    """Locate the codegraph CLI (PATH first, then the known Windows shim)."""
    found = shutil.which('codegraph') or shutil.which('codegraph.cmd')
    if found:
        return found
    return str(_FALLBACK_CMD) if _FALLBACK_CMD.exists() else None


def _run_codegraph(
    subcommand: str,
    workdir: Path,
    runner=subprocess.run,
    cli_path: str | None = None,
    timeout: int = 300,
) -> tuple[bool, str]:
    """Run `codegraph <subcommand>` for the workdir; (False, reason) on any failure."""
    cli = cli_path or find_codegraph_cli()
    if not cli:
        return False, 'codegraph CLI not found'
    try:
        proc = runner(['cmd', '/c', cli, subcommand, str(workdir)], cwd=workdir,
                      timeout=timeout)
    except (subprocess.TimeoutExpired, TimeoutError):
        return False, f'codegraph {subcommand} timed out after {timeout}s'
    except Exception as exc:  # best-effort: never block a run on bootstrap failure
        return False, f'{type(exc).__name__}: {exc}'
    output = getattr(proc, 'stdout', None) or ''
    rc = getattr(proc, 'returncode', 0)
    if rc != 0:
        return False, f'codegraph {subcommand} exit {rc}'
    return True, str(output)


def _update_index(
    workdir: Path,
    runner=subprocess.run,
    cli_path: str | None = None,
    timeout: int = 300,
) -> tuple[bool, str, str]:
    """R75: update an existing index. `sync` first (incremental, fast); on
    failure fall back to `index` (full rebuild — the only command that
    actually rebuilds, since `init` no-ops on an existing index).
    Returns (ok, cli_output, method) with method in {'sync', 'index'}.

    #459: the update targets `_index_root(workdir)`, which may be an ancestor —
    the index that actually serves this workdir. Syncing `workdir` instead
    would either fail (nothing indexed there) and rebuild a duplicate nested
    index, or leave the served index drifting.
    """
    target = _index_root(workdir) or Path(workdir)
    ok, detail = _run_codegraph('sync', target, runner, cli_path, timeout)
    if ok:
        return True, detail, 'sync'
    ok, detail = _run_codegraph('index', target, runner, cli_path, timeout)
    return ok, detail, 'index'


def _has_healthy_index(workdir: Path) -> bool:
    """An index for this workdir exists *and* is non-empty (partial/corrupt
    dirs re-init). #459: it may live at an ancestor, where codegraph resolves
    it from."""
    return _index_root(workdir) is not None


def boot_codegraph(
    workdir: Path,
    runner=subprocess.run,
    cli_path: str | None = None,
    timeout: int = 300,
) -> dict:
    """Bootstrap the workdir's codegraph index with a visible outcome.

    Returns {'status': 'ok'|'skipped'|'failed', 'reason': str|None} so the
    engine can emit a CODEGRAPH_BOOT event and, on failure, hint the model
    instead of leaving it to blind-retry broken tools (#33).
    """
    if _has_healthy_index(workdir):
        # #203: a present-but-stale index (sources newer than the index)
        # self-heals here — the daemon would otherwise serve a stale graph.
        # R75: update via sync (+ rebuild fallback); `init` would just no-op.
        if index_is_stale(workdir):
            ok, detail, method = _update_index(workdir, runner, cli_path, timeout)
            if ok:
                reason = 'index was stale; synced' if method == 'sync' \
                    else 'index was stale; rebuilt'
                root = _index_root(workdir)
                if root is not None and root != Path(workdir):
                    # #459: name the ancestor — "synced" against a path the
                    # user does not see is otherwise unattributable.
                    reason = f'{reason} (ancestor index at {root})'
                return {'status': 'ok', 'reason': reason}
            return {'status': 'failed', 'reason': f'stale index refresh failed: {detail}'}
        return {'status': 'skipped', 'reason': None}
    ok, detail = _run_codegraph('init', workdir, runner, cli_path, timeout)
    if ok:
        return {'status': 'ok', 'reason': None}
    return {'status': 'failed', 'reason': detail}


def boot_hint(status: dict) -> str | None:
    """One-line system-prompt hint when boot failed, so the model doesn't
    retry codegraph tools that will keep failing. None when usable."""
    if status.get('status') != 'failed':
        return None
    reason = status.get('reason') or 'unknown reason'
    return (
        f'Note: codegraph is unavailable in this project ({reason}). '
        'Do NOT call codegraph tools or retry indexing — navigate with '
        'read/grep instead.'
    )


def ensure_codegraph_index(
    workdir: Path,
    runner=subprocess.run,
    cli_path: str | None = None,
    timeout: int = 300,
) -> str | None:
    """Run `codegraph init` when the workdir has no `.codegraph` index.

    Returns the CLI output, None when skipped or on any failure.
    `runner` is injectable for tests. Prefer `boot_codegraph` (status dict).
    """
    if _has_healthy_index(workdir):
        return None
    ok, detail = _run_codegraph('init', workdir, runner, cli_path, timeout)
    return detail if ok else None


def refresh_codegraph_index(
    workdir: Path,
    runner=subprocess.run,
    cli_path: str | None = None,
    timeout: int = 120,
) -> str | None:
    """Update the workdir's index mid-run (R14): long sessions must not
    navigate stale code. R75: an existing index is *synced* (init no-ops on
    it; sync actually refreshes, with a full-rebuild fallback). A missing
    index is created with init. Best-effort — None on any failure, never
    raises."""
    if _has_healthy_index(workdir):
        ok, detail, _method = _update_index(workdir, runner, cli_path, timeout)
    else:
        ok, detail = _run_codegraph('init', workdir, runner, cli_path, timeout)
    return detail if ok else None
