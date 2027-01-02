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
"""Coding tools: list, read, grep, glob, plus surgical edits — all confined to the Workdir."""

import ast
import asyncio
import functools
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset

from codingdude.editmatch import (
    adapt_newlines,
    anchor_ending,
    find_similar_lines,
    replace_most_similar_chunk,
)
from codingdude.langs import LanguageSpec, spec_for
from codingdude.processes import ProcessRegistry
from codingdude.pyparse import parse_python

from .agent_caps import ONE_SHOT, cache_capabilities
from .approvals import DENIED, NEEDS_GATE
from .astdiff import describe_ast_change
from .config import ThinkingSetting
from .delegation_result import DelegationResult
from .directives import project_directives_guard
from .errors import GateRequired
from .security import format_findings, scan_source

if TYPE_CHECKING:
    from .apply import ApplyVerdict
    from .outcomes import RefusalReason

MAX_READ_BYTES = 256 * 1024
MAX_GREP_RESULTS = 50
MAX_FILE_BYTES = 2 * 1024 * 1024  # grep: skip files larger than this
SKIP_DIRS = {'.git', '.venv', 'node_modules', '__pycache__', '.mypy_cache', '.pytest_cache', '.scratch'}
# Plain (undotted) virtualenv dirs — same noise class as .venv; archlint's
# scanner skipped them before the shared rule existed.
_PLAIN_VENV_DIRS = frozenset({'venv'})
SECRET_MARKERS = ('KEY', 'TOKEN', 'SECRET', 'PASSWORD', 'CREDENTIAL')


def skip_dir(name: str) -> bool:
    """Is this one directory *name* outside the project's source?

    SKIP_DIRS, any .venv-prefixed sibling (.venv-verify & friends — the
    R75/#255 side-venv class), and plain venv dirs. .scratch is the harness's
    own scratch area (probes, restart logs) — never project source, so walkers
    skip it wholesale.

    This is the rule for a single name, so it fits a directory-pruning walk
    (`os.walk` + `dirnames[:]`, see impact._source_files). A walker that
    collects paths first and filters afterwards wants :func:`skip_parts`.
    """
    return name in SKIP_DIRS or name.startswith('.venv') or name in _PLAIN_VENV_DIRS


#: The one shared-set entry artifact scans must NOT skip: screenshots and
#: renders a run produces are routinely written into `.scratch`, and a scan
#: whose whole purpose is to surface a fresh image must be able to see it.
#: Source walkers keep skipping it — an output file is not project source.
ARTIFACT_KEEP = frozenset({'.scratch'})


def skip_parts(
    rel: Path,
    extra: frozenset[str] | set[str] = frozenset(),
    keep: frozenset[str] = frozenset(),
) -> bool:
    """Is any component of a *relative path* outside the project's source?

    The parts-aware twin of :func:`skip_dir`, for walkers that rglob the tree
    and then decide per file (`skip_parts(f.relative_to(root))`). Filtering
    those with bare `part in SKIP_DIRS` was the #374 defect: SKIP_DIRS holds
    neither the .venv-* side venvs nor plain `venv`, so ~24.7k files of
    third-party copies were parsed as project source and reported as
    dependents, definitions and dead code.

    `extra` adds caller-specific subtrees on top of the shared rule
    (semantic's `reference/`, a build output dir) without forking the rule
    itself; `keep` removes one shared-set entry for scans that look for
    *output* rather than source (:data:`ARTIFACT_KEEP`).
    """
    return any(
        (skip_dir(part) and part not in keep) or part in extra for part in rel.parts
    )


def _git_bash_exe() -> str | None:
    """Windows: locate Git Bash. Bare `bash` may resolve to the WSL stub
    (which fails with 'no installed distributions' when WSL has no distro),
    so prefer the bash shipped next to git itself."""
    git_exe = shutil.which('git')
    if git_exe:
        for base in (Path(git_exe).parent, Path(git_exe).parent.parent):
            cand = base / 'bin' / 'bash.exe'
            if cand.exists():
                return str(cand)
    for cand in (Path(r'C:\Program Files\Git\bin\bash.exe'),):
        if cand.exists():
            return str(cand)
    found = shutil.which('bash')
    if found and 'system32' not in found.lower():  # skip the WSL stub
        return found
    return None


def shell_argv(command: str, shell_bin: str = 'bash') -> list[str]:
    """Argv to run `command` under the configured shell (bash or powershell).

    One place, so the shell tool / coverage / fix-loop can't drift onto a
    hardcoded `bash` on Windows (self-review M10). On Windows `bash` means
    Git Bash, resolved explicitly so the WSL stub never wins.
    """
    if shell_bin == 'powershell':
        return ['powershell', '-NoProfile', '-Command', command]
    if os.name == 'nt':
        bash = _git_bash_exe()
        if bash is not None:
            return [bash, '-c', command]
    return ['bash', '-c', command]


# Names that contain a marker but are known-safe; extend if a benign
# variable is ever scrubbed (self-review L3). Empty today — SYSTEMROOT and
# the other Windows system vars don't contain a marker.
ENV_ALLOWLIST: frozenset[str] = frozenset()


def scrubbed_env() -> dict:
    """Child-process environment with secret-looking variables removed.

    The shell tool must not hand provider keys to arbitrary commands.
    Scrubbing stays deliberately conservative — any name *containing* a
    marker is dropped — so a real secret is never leaked; `ENV_ALLOWLIST`
    is the escape hatch for a benign name that happens to contain one.
    """
    import os

    return {
        k: v
        for k, v in os.environ.items()
        if k in ENV_ALLOWLIST
        or not any(marker in k.upper() for marker in SECRET_MARKERS)
    }

def _kill_tree_sync(pid: int) -> None:
    """Kill `pid` and its descendants (blocking; run via to_thread).

    proc.kill() only terminates the direct child — on Windows grandchildren
    (uv/python under bash) survive holding the pipes. taskkill /T walks the
    tree; on POSIX the process group covers it.
    """
    import logging
    import signal
    import subprocess

    try:
        if os.name == 'nt':
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(pid)],
                capture_output=True, timeout=10, check=False,
            )
        else:  # pragma: win32 no cover — POSIX branch
            getpgid = getattr(os, 'getpgid', None)
            killpg = getattr(os, 'killpg', None)
            if getpgid is not None and killpg is not None:
                killpg(getpgid(pid), getattr(signal, 'SIGKILL', signal.SIGTERM))
    except (OSError, subprocess.SubprocessError) as exc:
        logging.getLogger(__name__).warning('tree-kill of pid %s failed: %s', pid, exc)


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    """Best-effort close of a killed process's pipe transports.

    On the Proactor loop an abandoned pipe read never completes, so the
    transport lingers and can wedge loop shutdown (R30 #61)."""
    for reader in (proc.stdout, proc.stderr):
        if reader is None:
            continue
        transport = getattr(reader, '_transport', None)
        if transport is not None:
            try:
                transport.close()
            except Exception:  # noqa: BLE001 - cleanup must never raise
                pass


#: How long a tree kill may take to show up as an exit before the direct child
#: is terminated by handle instead (#494).
_KILL_GRACE_SECONDS = 5.0


async def _end_tree(
    proc: asyncio.subprocess.Process, registry: 'ProcessRegistry | None',
    *, drain: bool = False,
) -> tuple[bytes, bytes]:
    """Kill a command's process tree and return once it has exited (#494).

    One teardown for the timeout and the cancellation path, so neither can
    return with the child unreaped or leave the registry saying `running`.
    `taskkill` is itself a process that can fail or time out on a loaded
    machine; the direct child is then terminated by handle, so waiting for its
    exit always ends.

    `drain` collects what the pipes still hold before they are closed: a
    command killed at its timeout has usually printed the reason by then
    (#502), and that output used to be thrown away with the pipes.
    """
    await asyncio.to_thread(_kill_tree_sync, proc.pid)
    deadline = time.monotonic() + _KILL_GRACE_SECONDS
    while proc.returncode is None:
        if time.monotonic() >= deadline:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await asyncio.sleep(0.05)
    stdout = stderr = b''
    if drain:
        if proc.stdout is not None:
            stdout, _ = await _drain(proc.stdout)
        if proc.stderr is not None:
            stderr, _ = await _drain(proc.stderr)
    _close_pipes(proc)
    if registry is not None:
        registry.finish(proc.pid, status='killed', exit_code=proc.returncode)
    return stdout, stderr


class Captured(NamedTuple):
    """Result of a captured subprocess run (run_captured)."""
    code: int
    stdout: str
    stderr: str

    @property
    def combined(self) -> str:
        return (self.stdout + self.stderr).strip()


async def run_captured(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: int,
    env: dict | None = None,
    shell: bool = False,
    registry: 'ProcessRegistry | None' = None,
    keep_partial: bool = False,
) -> Captured | None:
    """Run a command, capture output, kill on timeout.

    `keep_partial` (#502): a command killed at its timeout returns what it had
    already printed, as `Captured(code=-1)`, instead of None. The old contract
    still holds for every caller that did not ask: None means "killed at the
    timeout", with the output gone.

    Returns None when the process was killed after  seconds —
    callers format their own timeout message. One place so timeout
    handling (kill, not orphan) and decode can't drift across call sites.

    `registry` (R28 Phase 1) records the command's lifecycle: spawn, exit,
    and whether it left background writers on the pipes.
    """
    if env is None:
        env = scrubbed_env()
    if shell:
        try:
            proc = await asyncio.create_subprocess_shell(
                ' '.join(argv), cwd=cwd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env)
        except OSError as exc:  # #146: WinError 206, bad shell, ...
            return Captured(code=-1, stdout='',
                            stderr=f'spawn failed: {type(exc).__name__}: {exc}')
    else:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env)
        except OSError as exc:  # FileNotFoundError (missing binary) is an OSError
            return Captured(code=-1, stdout='',
                            stderr=f'spawn failed: {type(exc).__name__}: {exc}')
    if registry is not None:
        registry.register(proc.pid, ' '.join(argv))
    try:
        # R21: wait on the *process*, not communicate()/proc.wait(). Both wait
        # for pipe EOF on Windows — a grandchild that inherited stdout/stderr
        # keeps the pipes open after the parent exits, so a finished command
        # would block to the full timeout, get killed, and lose its output.
        # Poll returncode instead: it is set the moment the process exits.
        deadline = time.monotonic() + timeout
        while proc.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if proc.returncode is None:
            partial_out, partial_err = await _end_tree(
                proc, registry, drain=keep_partial)
            if keep_partial:
                return Captured(
                    code=-1,
                    stdout=partial_out.decode(errors='replace'),
                    stderr=partial_err.decode(errors='replace'),
                )
            return None

        # Drain the pipes with a per-read grace window: stop as soon as the
        # parent has exited and a read times out (leftover pipe writers like
        # grandchildren would otherwise hold EOF forever). A stall means the
        # command spawned something that outlives it — registered as a
        # background orphan (R28 Phase 1), never killed here.
        assert proc.stdout is not None and proc.stderr is not None  # PIPEs above
        stdout, stdout_stalled = await _drain(proc.stdout)
        stderr, stderr_stalled = await _drain(proc.stderr)
        background = stdout_stalled or stderr_stalled
        if registry is not None:
            registry.finish(
                proc.pid, status='exited', exit_code=proc.returncode,
                background=background,
            )

        return Captured(
            code=proc.returncode if proc.returncode is not None else -1,
            stdout=stdout.decode(errors='replace'),
            stderr=stderr.decode(errors='replace'),
        )
    except BaseException:
        # R30 #61: cancellation (e.g. a caller's wait_for) must not orphan
        # the process tree — surviving children hold the pipes and wedge
        # the Windows Proactor loop close, hanging worker shutdown.
        if proc.returncode is None:
            await asyncio.shield(_end_tree(proc, registry))
        raise


async def _drain(reader: asyncio.StreamReader) -> tuple[bytes, bool]:
    """Collect output until EOF, or until a read stalls after the process
    ended (grandchild-held pipe). Callers must have awaited proc.wait().

    Returns (output, stalled): stalled=True means writers other than the
    finished process still held the pipe — a background spawner.
    """
    chunks: list[bytes] = []
    stalled = False
    while True:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=1.0)
        except TimeoutError:
            stalled = True
            break
        if not line:  # EOF
            break
        chunks.append(line)
    return b''.join(chunks), stalled


EditEmitter = Callable[[dict], None]

# EDIT_APPLIED before/after are forensic convenience — the file on disk (git)
# is the source of truth, and the frontend reads only `path`. Uncapped, full
# file contents measured 160.5MB of a 269MB session trace (~49KB/event avg).
# Cap oversized payloads head+tail (shell-output precedent) with an explicit
# marker; small payloads stay verbatim.
_TRACE_HEAD_CHARS = 2000
_TRACE_TAIL_CHARS = 1000


def _cap_for_trace(text: str) -> str | None:
    """Head+tail capped copy for the trace event, or None when it fits."""
    if len(text) <= _TRACE_HEAD_CHARS + _TRACE_TAIL_CHARS:
        return None
    omitted = len(text) - _TRACE_HEAD_CHARS - _TRACE_TAIL_CHARS
    return (
        text[:_TRACE_HEAD_CHARS]
        + f'\n...[{omitted} chars truncated - full content recoverable via git]...\n'
        + text[-_TRACE_TAIL_CHARS:]
    )


def _read_verbatim(target: Path) -> str:
    """UTF-8 strict read that preserves the file's line endings verbatim (R12 #2)."""
    with open(target, encoding='utf-8', errors='strict', newline='') as f:
        return f.read()


def _replace_with_retry(tmp: Path, target: Path) -> None:
    """`os.replace`, retried briefly to absorb a transient lock (R24 #38).

Split out of `_atomic_write` so a caller whose bytes are written by *another
process* publishes under the same rule (#381): Windows refuses to replace a
target some other handle holds without share-delete — an editor, an AV
scanner, a browser that is displaying the file — and that refusal passes.
Raises PermissionError naming the target when it does not pass.
"""
    last_exc: PermissionError | None = None
    for attempt in range(3):
        try:
            os.replace(tmp, target)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.05 * (attempt + 1))
    raise PermissionError(
        f'{target} is locked by another process; write not applied.'
    ) from last_exc


#: What every atomic-write sidecar is called (R24 #38). Owned here because this
#: is the layer that writes one, and imported by anything else that publishes a
#: file written by another process (#381), so "a file we are mid-way through" has
#: exactly one spelling in this codebase.
ATOMIC_TEMP_SUFFIX = '.codingdude-tmp'


def _atomic_write(target: Path, text: str) -> None:
    """Atomic text write: temp file in the same directory + os.replace (R12 #3).

R24 (#38): the temp name carries a uuid so concurrent writers to the same
target never collide on it (WinError 32 on Windows), and os.replace is
retried briefly to absorb transient locks on the target (AV, open editors).
Raises PermissionError naming the locked path if it stays locked.
"""
    tmp = target.with_name(f'{target.name}.{uuid.uuid4().hex}{ATOMIC_TEMP_SUFFIX}')
    try:
        with open(tmp, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _ts_symbol_replacement(
    before: str, path: str, symbol: str, new_body: str, spec: LanguageSpec
) -> tuple[str, str]:
    """Resolve and rewrite a symbol via tree-sitter; return (new_text, summary)."""
    import textwrap

    from codingdude.tsedit import describe_ts_change, ts_symbol_spans

    src = before.encode('utf-8')
    spans = ts_symbol_spans(src, spec)
    candidates = {
        name: span
        for name, span in spans.items()
        if name.rsplit('.', 1)[-1] == symbol
    }
    if len(candidates) > 1:
        raise ModelRetry(
            f'symbol {symbol!r} is ambiguous in {path} — matches: '
            f'{", ".join(sorted(candidates))}. Use the qualified name.'
        )
    if symbol in spans:
        start, end = spans[symbol]
    elif candidates:
        start, end = next(iter(candidates.values()))
    else:
        known = ', '.join(sorted(spans)) or '(none)'
        raise ModelRetry(
            f'symbol {symbol!r} not found in {path}. Top-level definable '
            f'symbols: {known}.'
        )

    body = textwrap.dedent(new_body).rstrip('\n')
    lines = before.splitlines(keepends=True)
    eol = '\r\n' if lines and lines[0].endswith('\r\n') else '\n'
    # Re-indent to the replaced symbol's original indentation; text before
    # the span on its first line (e.g. 'export ') is preserved verbatim.
    line_start = src.rfind(b'\n', 0, start) + 1
    indent_match = re.match(rb'[ \t]*', src[line_start:start])
    indent = indent_match.group(0).decode('utf-8') if indent_match else ''
    if indent:
        body = '\n'.join(
            indent + ln if ln.strip() else ln for ln in body.split('\n')
        )
    replacement = body.encode('utf-8').replace(b'\n', eol.encode())
    after_bytes = src[:start] + replacement + src[end:]
    summary = describe_ts_change(src, after_bytes, spec)
    return after_bytes.decode('utf-8'), summary


def changed_line_numbers(before: str, after: str) -> set[int]:
    """1-based line numbers in `after` touched by the before→after edit.

    difflib opcodes → every line an insert/replace touched. Empty `before`
    (new file) marks all lines changed, so the whole file stays gated.
    """
    import difflib

    changed: set[int] = set()
    sm = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines())
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag in ('insert', 'replace'):
            changed.update(range(j1 + 1, j2 + 1))
    return changed


def partition_findings(
    findings: list[dict], changed: set[int]
) -> tuple[list[dict], list[dict]]:
    """Split gate findings into (blocking, pre-existing).

    Findings on lines the edit touched (or line 0 / unattributed) block;
    findings elsewhere existed before the edit and are reported as warnings —
    they can never be fixed by retrying, and blocking on them exhausted the
    retry budget on files that were already flagged (gate diff-scope fix).
    """
    blocking = [f for f in findings if f['line'] == 0 or f['line'] in changed]
    preexisting = [f for f in findings if f['line'] != 0 and f['line'] not in changed]
    return blocking, preexisting


def build_toolset(
    workdir: Path,
    on_edit: EditEmitter | None = None,
    read_only: bool = False,
    approvals=None,
    capture: Callable[[Path], None] | None = None,
    refuse_edit: Callable[[str], str | None] | None = None,
) -> FunctionToolset:  # noqa: C901
    """Build the toolset bound to a Workdir (via closure). read_only strips edits.
    `capture(abs_path)` snapshots a file before the agent modifies it (checkpoints).

    `approvals` (an ApprovalPolicy) gates AGENT.md edits — the Project Context
    changes only with explicit consent (spec story 26).

    `refuse_edit(relative path)` says why a file may not be changed here, or None.
    """

    def resolve(path: str) -> Path:
        target = (workdir / path).resolve()
        root = workdir.resolve()
        try:
            relative = target.relative_to(root)
        except ValueError:
            raise ModelRetry(
                f'Path {path!r} is outside the Workdir. '
                'Only paths inside the Workdir are accessible.'
            ) from None
        if '.git' in relative.parts:
            # R92 #339: git metadata is not reachable through the file tools.
            # The pre-push review record lives there and a write could fabricate
            # one — the gate must not be bypassable with write_file. Read git
            # state through the git tools instead.
            raise ModelRetry(
                f'Path {path!r} is inside the git directory. Git metadata is not '
                'accessible through the file tools — use the git tools for repo '
                'state.'
            )
        return target

    # R12 staleness registry: last-observed (mtime_ns, size) per relative path.
    observed: dict[str, tuple[int, int]] = {}

    def observe(rel: str, target: Path) -> None:
        st = target.stat()
        observed[rel] = (st.st_mtime_ns, st.st_size)

    def check_stale(rel: str, target: Path) -> None:
        rec = observed.get(rel)
        if rec is None:
            return
        st = target.stat()
        if (st.st_mtime_ns, st.st_size) != rec:
            # Gate diff-scope: hand the model the fresh bytes in the same
            # retry, so the re-read round-trip is not paid (a live concurrent
            # writer used to burn the whole retry budget on this race).
            fresh = _read_verbatim(target)[:6000]
            raise ModelRetry(
                f'{rel} changed since it was last read — re-edit using THIS '
                'current content (concurrent change; refusing to overwrite '
                f'blind):\n\n{fresh}'
            )

    def list_dir(path: str = '.') -> str:
        target = resolve(path)
        if not target.exists():
            return f'(directory not found: {path} — list_dir "." to see what exists)'
        entries = sorted(
            target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())
        )
        return '\n'.join(
            f"{'d' if e.is_dir() else '-'} {e.name}" for e in entries
        ) or '(empty)'

    def read_file(
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """Read a text file, optionally a 1-based inclusive line range.

        Without a range the file is returned verbatim (up to the byte cap).
        With `start_line`/`end_line`, only those lines are returned and the
        result names the total number of lines and what was left out.
        """
        target = resolve(path)
        if not target.is_file():
            raise ModelRetry(f'{path!r} is not a file (list_dir first to explore).')
        try:
            with open(target, encoding='utf-8', errors='strict', newline='') as f:
                text = f.read()
        except UnicodeDecodeError:
            with open(target, encoding='utf-8', errors='replace', newline='') as f:
                text = f.read()
        observe(path, target)
        if start_line is None and end_line is None:
            if len(text) <= MAX_READ_BYTES:
                return text
            shown = text[:MAX_READ_BYTES]
            total = len(re.findall(r'[^\n]*\n|[^\n]+', text))
            lines_shown = len(re.findall(r'[^\n]*\n|[^\n]+', shown))
            return shown + (
                f'\n[read_file: truncated at {MAX_READ_BYTES} bytes; '
                f'lines 1-{lines_shown} of {total} shown, '
                f'{total - lines_shown} lines omitted]'
            )
        if start_line is not None and start_line < 1:
            raise ModelRetry('start_line is 1-based; it must be at least 1.')
        if end_line is not None and end_line < 1:
            raise ModelRetry('end_line is 1-based; it must be at least 1.')
        lines = re.findall(r'[^\n]*\n|[^\n]+', text)
        total = len(lines)
        first = start_line if start_line is not None else 1
        last = end_line if end_line is not None else total
        if last < first:
            raise ModelRetry(
                f'end_line {last} is before start_line {first}.')
        if first > total:
            body = ''
        else:
            body = ''.join(lines[first - 1:last if last <= total else total])
        last_shown = min(last, total)
        before = first - 1
        after = max(0, total - last_shown)
        note = (
            f'[read_file: lines {first}-{last_shown} of {total}'
            f' ({before} before, {after} after omitted)]\n'
            if first <= total else
            f'[read_file: 0 lines selected; file has {total} lines]\n'
        )
        if len(body) > MAX_READ_BYTES:
            body = body[:MAX_READ_BYTES]
            note = note.rstrip('\n') + (
                f'; truncated at {MAX_READ_BYTES} bytes]\n')
        return note + body

    def grep(pattern: str, path: str = '.') -> str:
        target = resolve(path)
        if not target.exists():
            return f'(path not found: {path} — list_dir "." to see what exists)'
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise ModelRetry(
                f'{pattern!r} is not a valid regular expression: {exc}') from None
        results: list[str] = []
        files = [target] if target.is_file() else sorted(target.rglob('*'))
        for f in files:
            if not f.is_file() or skip_parts(f.relative_to(workdir)):
                continue
            try:
                data = f.read_text(encoding='utf-8', errors='replace')[:MAX_FILE_BYTES]
                for i, line in enumerate(data.splitlines(), 1):
                    if rx.search(line):
                        results.append(f'{f.relative_to(workdir)}:{i}: {line.strip()}')
                        if len(results) >= MAX_GREP_RESULTS:
                            return '\n'.join(results) + '\n(truncated)'
            except OSError:
                continue
        return '\n'.join(results) or '(no matches)'

    def glob(pattern: str) -> str:
        root = workdir.resolve()
        # Refuse patterns that climb out of the Workdir (mirrors resolve()).
        if Path(pattern).is_absolute() or '..' in Path(pattern).parts:
            raise ModelRetry(
                f'Glob pattern {pattern!r} escapes the Workdir. '
                'Use a relative pattern inside the project.'
            )
        matches = sorted(
            str(m.relative_to(root)) for m in root.glob(pattern) if m.is_file()
        )
        return '\n'.join(matches) or '(no matches)'

    def emit_edit(path: str, before: str, after: str) -> None:
        if on_edit:
            event: dict = {
                'type': 'EDIT_APPLIED', 'kind': 'edit', 'path': path,
            }
            for name, text in (('before', before), ('after', after)):
                capped = _cap_for_trace(text)
                if capped is None:
                    event[name] = text
                else:
                    event[name] = capped
                    event[f'{name}_len'] = len(text)
            on_edit(event)

    def _guard_project_context(path: str) -> None:
        """Directives files (AGENT.md, DIRECTIVES.md) always need a gate."""
        if not project_directives_guard(path):
            return
        if approvals is None:
            raise ModelRetry(
                f'{path} is a directives file; editing it requires the approval '
                'system, which is not active in this run.'
            )
        if not approvals.yolo:
            raise GateRequired(f'edit {path}')

    def _security_gate(
        path: str, content: str, suffix: str, before: str = ''
    ) -> str:
        """R47 #155: scan content before it hits disk; findings block the write.

        Gate diff-scope: only findings on lines this edit touched block the
        write. Pre-existing findings elsewhere come back as a warning string
        for the tool result — retrying cannot fix them. So does a syntax error
        the edit brings in: a change of several edits may pass through one.
        """
        import tempfile

        from .syntax_check import broken_syntax

        syntax = broken_syntax(path, before, content)

        with tempfile.TemporaryDirectory() as td:
            findings = scan_source(path, content, suffix, Path(td))
        if not findings:
            return syntax
        blocking, preexisting = partition_findings(
            findings, changed_line_numbers(before, content)
        )
        if blocking:
            raise ModelRetry(format_findings(path, blocking))
        if not preexisting:
            return syntax
        lines = [syntax] if syntax else []
        lines += [f'security gate: pre-existing findings in {path} '
                 '(not introduced by this edit, not blocking):']
        lines.extend(
            f'  - :{f["line"]} [{f["severity"]}] {f["id"]}: {f["message"]}'
            for f in preexisting
        )
        return '\n'.join(lines)

    def edit_file(path: str, old_text: str, new_text: str) -> str:
        """Replace `old_text` with `new_text` — the match must be unique.

        Keep one call under 30 KB of new text: a bigger payload is cut off by
        the output limit and arrives as invalid JSON. Split a large rewrite
        into several edits.
        """
        _guard_project_context(path)
        if capture:
            capture(resolve(path))
        target = resolve(path)
        check_stale(path, target)
        try:
            before = _read_verbatim(target)
        except UnicodeDecodeError:
            raise ModelRetry(
                f'{path} is not valid UTF-8; refusing to edit it to avoid '
                'silent corruption. Convert or repair the encoding first.'
            ) from None
        # Byte-faithful fast path: old_text as given (the model copied it
        # verbatim). Anything else goes through the layered matcher, which
        # handles CRLF mismatch, indent drift, and '...' elision.
        if old_text in before:
            if before.count(old_text) > 1:
                raise ModelRetry(
                    f'old_text appears more than once in {path} '
                    f'({before.count(old_text)} times). Include more '
                    'surrounding context so the match is unique.'
                )
            index = before.find(old_text)
            eol = anchor_ending(before, index, len(old_text))
            after = before.replace(old_text, adapt_newlines(new_text, eol), 1)
        else:
            replaced = replace_most_similar_chunk(before, old_text, new_text)
            if replaced is None:
                hint = find_similar_lines(old_text, before)
                msg = (
                    f'old_text not found in {path}. Re-read the file and copy '
                    'the exact text to replace, including whitespace.'
                )
                if hint:
                    msg += f'\nDid you mean to match these lines?\n\n{hint}\n'
                raise ModelRetry(msg)
            after = replaced
        warn = _security_gate(path, after, target.suffix, before)
        _atomic_write(target, after)
        # Verify + rollback (R12 #3): the file on disk must equal what we
        # meant to write, or the original bytes go back.
        written = _read_verbatim(target)
        if written != after:
            # Restore original bytes directly — not via _atomic_write, so a
            # broken write primitive can't take the rollback down with it.
            target.write_bytes(before.encode('utf-8'))
            raise ModelRetry(
                f'write verification failed for {path}; original content '
                'restored. Do not retry unchanged — inspect the file first.'
            )
        observe(path, target)
        summary = (
            describe_ast_change(before, after) if target.suffix == '.py' else ''
        )
        emit_edit(path, before, after)
        return f'edited {path}' + (f'\n{summary}' if summary else '') + (
            f'\n{warn}' if warn else ''
        )

    def _parse_module(target: Path, text: str):
        try:
            return parse_python(text)
        except SyntaxError:
            raise ModelRetry(
                f'{target.name} does not parse as Python; edit_symbol needs a '
                'valid-syntax file (use edit_file instead).'
            ) from None

    def edit_symbol(path: str, symbol: str, new_body: str) -> str:
        """Replace a top-level function/class or method body by symbol name.

        `symbol` is a qualified name: 'my_func', 'MyClass', or 'MyClass.method'.
        `new_body` is the complete replacement definition (dedented if needed).
        Preferred over edit_file for whole-symbol rewrites — it cannot miss or
        duplicate matches.

        Keep one call under 30 KB of new text: larger arrives truncated, as
        invalid JSON. Replace the symbol with a shorter body first, then fill
        the rest in with edit_file.
        """
        import textwrap

        _guard_project_context(path)
        if capture:
            capture(resolve(path))
        target = resolve(path)
        check_stale(path, target)
        try:
            before = _read_verbatim(target)
        except UnicodeDecodeError:
            raise ModelRetry(
                f'{path} is not valid UTF-8; refusing to edit it to avoid '
                'silent corruption.'
            ) from None
        if target.suffix == '.py':
            tree = _parse_module(target, before)
        else:
            spec = spec_for(target.suffix)
            if spec is None:
                raise ModelRetry(
                    f'edit_symbol does not support {target.suffix} files '
                    '(no grammar registered); use edit_file instead.'
                )
            if spec.navigation_only:
                raise ModelRetry(
                    f'{target.suffix} files are navigation-only; use '
                    'edit_file for edits.'
                )
            after, summary = _ts_symbol_replacement(
                before, path, symbol, new_body, spec
            )
            warn = _security_gate(path, after, target.suffix, before)
            _atomic_write(target, after)
            written = _read_verbatim(target)
            if written != after:
                target.write_bytes(before.encode('utf-8'))
                raise ModelRetry(
                    f'write verification failed for {path}; original content '
                    'restored. Do not retry unchanged — inspect the file first.'
                )
            observe(path, target)
            emit_edit(path, before, after)
            result = f'edited {path}: replaced {symbol}' + (
                f'\n{warn}' if warn else ''
            )
            if summary:
                result += f'\n{summary}'
            return result
        # Collect qualified names: top-level defs/classes and their direct
        # methods, with byte-accurate line spans (decorators included).
        spans: dict[str, list[int]] = {}  # qualified name -> [start_line, end_line]
        for node in tree.body:
            if not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            start = min(
                [d.lineno or node.lineno for d in node.decorator_list]
                + [node.lineno]
            )
            spans[node.name] = [start, node.end_lineno or node.lineno]
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(
                        child, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ):
                        spans[f'{node.name}.{child.name}'] = [
                            min(
                                [
                                    d.lineno
                                    for d in child.decorator_list
                                ]
                                + [child.lineno]
                            ),
                            child.end_lineno or child.lineno,
                        ]

        candidates = {
            name: span
            for name, span in spans.items()
            if name.rsplit('.', 1)[-1] == symbol
        }
        if len(candidates) > 1:
            # A bare name colliding with a method (or several) is ambiguous;
            # only an exact qualified match is unambiguous.
            raise ModelRetry(
                f'symbol {symbol!r} is ambiguous in {path} — matches: '
                f'{", ".join(sorted(candidates))}. Use the qualified name.'
            )
        if symbol in spans:
            start, end = spans[symbol]
        elif candidates:
            start, end = next(iter(candidates.values()))
        else:
            known = ', '.join(sorted(spans)) or '(none)'
            raise ModelRetry(
                f'symbol {symbol!r} not found in {path}. Top-level '
                f'definable symbols: {known}.'
            )

        body = textwrap.dedent(new_body).rstrip('\n')
        lines = before.splitlines(keepends=True)
        eol = '\r\n' if lines and lines[0].endswith('\r\n') else '\n'
        # Re-indent to the replaced symbol's original indentation, so a
        # dedented method body stays inside its class.
        indent_match = re.match(r'[ \t]*', lines[start - 1])
        indent = indent_match.group(0) if indent_match else ''
        if indent:
            body = '\n'.join(
                indent + ln if ln.strip() else ln
                for ln in body.split('\n')
            )
        replacement = body + eol
        after = ''.join(lines[: start - 1]) + replacement + ''.join(lines[end:])
        warn = _security_gate(path, after, target.suffix, before)
        _atomic_write(target, after)
        written = _read_verbatim(target)
        if written != after:
            target.write_bytes(before.encode('utf-8'))
            raise ModelRetry(
                f'write verification failed for {path}; original content '
                'restored. Do not retry unchanged — inspect the file first.'
            )
        observe(path, target)
        summary = describe_ast_change(before, after)
        emit_edit(path, before, after)
        result = f'edited {path}: replaced {symbol}' + (
            f'\n{warn}' if warn else ''
        )
        if summary:
            result += f'\n{summary}'
        return result

    def write_file(path: str, content: str) -> str:
        """Create a new file (with parent dirs). Existing non-empty files must use edit_file.

        CRITICAL for heredocs and multi-line strings: never retype large
        static chunks (SQL, HTML templates, scripts) from memory — mangling
        their whitespace breaks them. Compose files with generated code and
        text content; when replacing heredoc-heavy code in an existing file,
        include the entire heredoc (delimiters included) in the match.

        Keep one call under 30 KB: a bigger payload is cut off by the output
        limit and arrives as invalid JSON. For a longer file, write the first
        part, then append the rest with edit_file.
        """
        _guard_project_context(path)
        if capture:
            capture(resolve(path))
        target = resolve(path)
        try:
            existed = _read_verbatim(target) if target.exists() else ''
        except UnicodeDecodeError:
            raise ModelRetry(
                f'{path} is not valid UTF-8; refusing to overwrite it.'
            ) from None
        if existed.strip():
            raise ModelRetry(
                f'{path} already exists and is not empty — use edit_file to change it.'
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        warn = _security_gate(path, content, target.suffix)
        _atomic_write(target, content)
        observe(path, target)
        emit_edit(path, existed, content)
        return f'wrote {path}' + (f'\n{warn}' if warn else '')

    # Lost-update guard: parallel tool calls in one block run concurrently;
    # two edits to the same file both read the same `before`, then the later
    # atomic write clobbered the earlier one. Serialize the whole
    # read-modify-write-observe critical section per resolved path.
    _path_locks: dict[str, threading.Lock] = {}
    _locks_guard = threading.Lock()

    def _path_lock(target: Path) -> threading.Lock:
        with _locks_guard:
            return _path_locks.setdefault(str(target), threading.Lock())

    def _locked_edit(fn):
        @functools.wraps(fn)
        def wrapper(path: str, *args, **kwargs):
            target = resolve(path)
            why = refuse_edit(target.relative_to(
                workdir.resolve()).as_posix()) if refuse_edit else None
            if why:
                raise ModelRetry(why)
            with _path_lock(target):
                return fn(path, *args, **kwargs)
        return wrapper

    tools: list[Callable] = [list_dir, read_file, grep, glob]
    if not read_only:
        tools += [
            _locked_edit(edit_file),
            _locked_edit(write_file),
            _locked_edit(edit_symbol),
        ]
    return FunctionToolset(tools)


async def _resolve_gate(policy, command: str, always: bool = False,
                        pattern: str | None = None) -> None:
    """Resolve a gated action: ask the user (interactive) or abort (headless).

    - no ask callback → GateRequired (headless abort, ADR-0003)
    - 'approve' → run once
    - 'pattern' → approve for the session; on always-gated actions the pattern
      is never persisted (only this one run goes through)
    - 'deny' → ModelRetry so the model knows the user said no

    `pattern` overrides the derived one for a gated NON-shell action (the apply
    gate, R111 DE-5): its command text is a description, so there is nothing
    for `pattern_for` to derive a safe pattern from.
    """
    if policy is None or policy.ask is None:
        raise GateRequired(command)
    answer = await policy.ask(command)
    if answer == 'deny':
        raise ModelRetry(
            f'User DENIED this action: {command}. Do not retry it unchanged; '
            'continue the task another way or ask the user what to do instead.'
        )
    if answer == 'pattern' and not always:
        # One source of truth for what a pattern covers — never the bare
        # leading token, or an interpreter approval unlocks the interpreter
        # (self-review C1).
        pattern = pattern or policy.pattern_for(command)
        policy.approve_pattern(pattern)
        if policy.on_pattern:
            policy.on_pattern(pattern)


#: The most a shell call may run for (#502): a longer job is a wait_for, not
#: a longer timeout. The default stays 120 s.
MAX_SHELL_TIMEOUT_SECONDS = 1800
#: The most a shell command may sleep for before it is refused outright (#502).
MAX_SHELL_SLEEP_SECONDS = 30

_GIT_PUSH_RE = re.compile(r'\bgit\b[^;&|\n]*\bpush\b')
#: A sleep that is a statement of its own - PowerShell's Start-Sleep (seconds
#: or -Milliseconds), cmd's `timeout /t`, POSIX `sleep`. Anchored to a statement
#: boundary so a pattern that merely says "sleep" is not read as one.
_SLEEP_RE = re.compile(
    r'(?:^|[;\n&|{(])\s*'
    r'(?:start-sleep\s+(?:-seconds\s+|-s\s+)?(\d+(?:\.\d+)?)'
    r'|start-sleep\s+-milliseconds\s+(\d+)'
    r'|sleep\s+(\d+(?:\.\d+)?)'
    r'|timeout\s+/t\s+(\d+))',
    re.IGNORECASE,
)


def sleep_seconds(command: str) -> float:
    """The total this shell command would sleep, in seconds (#502).

    Every sleep statement it contains is added up, so a polling loop written
    as two sleeps is refused on the sum, not on the larger one.
    """
    total = 0.0
    for m in _SLEEP_RE.finditer(command or ''):
        seconds, millis, posix, cmd_timeout = m.groups()
        if millis:
            total += int(millis) / 1000.0
        elif cmd_timeout:
            total += float(cmd_timeout)
        elif posix:
            total += float(posix)
        else:
            total += float(seconds)
    return total


def out_of_project_copy(command: str, workdir: Path) -> str:
    """Reason a shell command would create a checkout outside the project, or ''.

    Ceiling: a script invoked by name that clones internally is not detected
    (same as _is_direct_git_push); closing that needs the sandbox/lane layer.
    """
    import shlex

    from .worktrees import _inside_project

    resolved_workdir = workdir.resolve()

    def _tokenize(command: str) -> list[str]:
        # Quote-aware: a double- or single-quoted argument is ONE token, even
        # with spaces inside. posix=False keeps backslashes literal (no escape
        # handling); surrounding quotes are stripped afterwards. On a tokeniser
        # error, fall back to the plain split.
        try:
            tokens = shlex.split(command, posix=False)
        except ValueError:
            return command.split()
        out = []
        for tok in tokens:
            if len(tok) >= 2 and (tok[0] == tok[-1] == '"' or tok[0] == tok[-1] == "'"):
                tok = tok[1:-1]
            out.append(tok)
        return out

    tokens = _tokenize(command)

    # A leading `cd <dir>` or a `-C <dir>` flag moves the target's base.
    base = resolved_workdir
    for i, tok in enumerate(tokens):
        if tok == 'cd' and i + 1 < len(tokens):
            base = Path(tokens[i + 1]).resolve()
            break
        if tok == '-C' and i + 1 < len(tokens):
            base = Path(tokens[i + 1]).resolve()
            break

    def _resolve(target: str) -> Path:
        p = Path(target)
        return p.resolve() if p.is_absolute() else (base / p).resolve()

    # git worktree add <path> ...
    for i, tok in enumerate(tokens):
        if tok == 'worktree' and i + 1 < len(tokens) and tokens[i + 1] == 'add':
            if any(t == 'git' for t in tokens[:i]):
                j = i + 2
                path = None
                while j < len(tokens):
                    tok = tokens[j]
                    if tok.startswith('-'):
                        if tok in ('-b', '-c', '-g') and j + 1 < len(tokens):
                            j += 2
                        else:
                            j += 1
                    else:
                        path = tok
                        break
                if path and not _inside_project(resolved_workdir, _resolve(path)):
                    return (
                        f'git worktree add {path!r} would create a checkout '
                        f'outside the project folder {resolved_workdir}'
                    )
                break

    # git clone <url> [<path>]
    for i, tok in enumerate(tokens):
        if tok == 'clone' and any(t == 'git' for t in tokens[:i]):
            j = i + 1
            url = None
            path = None
            while j < len(tokens):
                tok = tokens[j]
                if tok.startswith('-'):
                    if tok in ('-b', '-c', '-g', '-m', '-o', '-r', '-u', '-w',
                               '--branch', '--depth') and j + 1 < len(tokens):
                        j += 2
                    else:
                        j += 1
                else:
                    if url is None:
                        url = tok
                    elif path is None:
                        path = tok
                    j += 1
            if url is None:
                break
            target = path if path else url.rstrip('/').split('/')[-1]
            if not _inside_project(resolved_workdir, _resolve(target)):
                return (
                    f'git clone {url!r} would create a checkout at {target!r}, '
                    f'outside the project folder {resolved_workdir}'
                )
            break

    return ''


def _is_direct_git_push(command: str) -> bool:
    """True when a shell command spells out a git push (R92 #339).

    Deliberately broad: any command segment mentioning `git ... push` is
    refused, false positives included (`git log --grep push`) — the gate
    outranks the odd refused read-only command, and the refusal says what to
    run instead. Ceiling: a script invoked by name that pushes internally is
    not detected; closing that needs the sandbox/lane layer, not a regex.
    """
    return bool(_GIT_PUSH_RE.search(command))


def build_shell_toolset(
    workdir: Path, policy, shell_bin: str = 'bash',
    on_render: Callable[[str], None] | None = None,
    registry: ProcessRegistry | None = None,
    lane=None,
) -> FunctionToolset:
    """The shell tool, gated by the ApprovalPolicy.

    `on_render(relative_path)` is called for image files a command creates
    (capture hook, R1): screenshots auto-register as renders instead of
    staying orphan scratch files.

    `registry` (R28 Phase 1) records every spawned command so HITL can see
    the agent's processes; visibility only — no behavior change.

    `lane` (#297 DE-3): when a ready long-run lane is set, the shell
    delegates the whole command lifecycle — approval gating, container
    exec, tier labeling — to exec_in_sandbox_dir via lane.run(); the host
    path below stays byte-identical for every other run.
    """

    def _mask_workdir(command: str) -> str:
        """Blank out references to the Workdir itself before the approval
        decision: `cd G:/proj && ...` targets the project the agent is
        already confined to and must not read as an outside path."""
        resolved = workdir.resolve()
        backslash = chr(92)
        variants = {
            str(workdir),
            str(resolved),
            str(resolved).replace(backslash, '/'),
            str(resolved).lower().replace(backslash, '/'),
            '/' + workdir.drive.lower() + str(resolved)[2:].replace(backslash, '/'),
        }
        masked = command
        for variant in variants:
            if variant:
                masked = masked.replace(variant, '.')
        return masked

    async def shell(command: str, timeout: int = 120) -> str:
        """Run one shell command in the project workdir.

        The shell is PowerShell on Windows, bash elsewhere. There is no grep,
        head, tail or sed: `Select-String -Pattern x` replaces grep,
        `-TotalCount N` / `-Tail N` replace head and tail, and
        `-replace 'a', 'b'` replaces sed. Anything longer than one line of
        Python goes in a file under `.scratch/`, run as a file - a long
        `python -c` one-liner is where quoting goes wrong.

        `timeout` is seconds: default 120, **at most 1800**. A command that
        runs out of time is killed and whatever it had printed is returned.

        Do not wait with `Start-Sleep` over 30 seconds: use `wait_for`, which
        returns the moment the process or the CI run ends.
        """
        if _is_direct_git_push(command):
            # R92 #339: the shell is a second route to the remote and knows
            # nothing about the review record. Pushing goes through git_push,
            # which refuses without a recorded review.
            raise ModelRetry(
                '`git push` through the shell bypasses the pre-push review gate '
                '(R92 #339). Use the git_push tool — it refuses unless a recorded '
                'review covers the diff — or call record_review first.'
            )
        reason = out_of_project_copy(command, workdir)
        if reason:
            # R118: the shell is a second route to a checkout, and a copy
            # created outside the project folder is invisible to the agent.
            raise ModelRetry(
                f'{reason}. Code copies must stay inside the project folder '
                f'{workdir.resolve()}: create them in .codingdude-worktrees/ via '
                'the worktree tools, or in .scratch/.'
            )
        if lane is not None and lane.sandbox_ready:
            # DE-3: the lane owns gating + execution (exec_in_sandbox_dir
            # core); the per-call timeout arg is the core's EXEC_TIMEOUT.
            return await lane.run(command)
        waited = sleep_seconds(command)
        if waited > MAX_SHELL_SLEEP_SECONDS:
            # #502: polling a CI run or a process with a sleep was the single
            # largest cost in a month of traces. Waiting has its own tool,
            # and it returns the moment the thing ends.
            raise ModelRetry(
                f'a sleep of {waited:g} s is refused (limit '
                f'{MAX_SHELL_SLEEP_SECONDS} s): this is polling, not work. '
                'Use wait_for(pid=...) for a process this session started, or '
                'wait_for(ci=...) for a CI run - it returns as soon as it ends.'
            )
        timeout = max(1, min(int(timeout), MAX_SHELL_TIMEOUT_SECONDS))
        decision = policy.decide(_mask_workdir(command))
        if decision in (NEEDS_GATE, DENIED):
            await _resolve_gate(policy, command, always=decision == DENIED)
        argv = shell_argv(command, shell_bin)
        started = time.time()
        cap = await run_captured(argv, cwd=workdir, timeout=timeout,
                                 registry=registry, keep_partial=True)
        if cap is None:  # legacy callers of run_captured: nothing kept
            return 'exit code: -1 (timed out)'
        if cap.code == -1 and 'spawn failed' not in cap.stderr:
            # #502: killed at the timeout - the output produced so far is
            # the reason it hung, so it is returned, not thrown away.
            partial = cap.combined
            head = f'exit code: -1 (timed out after {timeout}s)'
            if not partial:
                return head + '\nno output before the timeout'
            return head + '\n' + partial
        if on_render is not None:
            _register_new_renders(workdir, started, on_render)
        output = cap.combined
        if len(output) > 8000:
            output = output[:4000] + '\n...\n' + output[-4000:]
        return f'exit code: {cap.code}\n{output}'

    def process_list() -> str:
        """Processes this session spawned, newest first."""
        rows = registry.snapshot() if registry is not None else []
        if not rows:
            return 'no processes registered'
        lines = [
            f"pid {r['pid']}  {r['status']}"
            + (' (background)' if r.get('background') else '')
            + f"  {r['command']}"
            for r in rows
        ]
        return '\n'.join(lines)

    def process_poll(pid: str) -> str:
        """Check whether a registered process is still running."""
        if registry is None:
            return 'process registry unavailable'
        record = registry.poll(_pid(pid))
        if record is None:
            return (
                f'pid {pid} was not registered by this session; '
                'use process_list to see known processes.'
            )
        return (
            f"pid {record['pid']}  {record['status']}"
            + (' (background)' if record.get('background') else '')
            + f"  {record['command']}"
        )

    def process_kill(pid: str) -> str:
        """Kill a process this session spawned (registered pids only)."""
        if registry is None:
            return 'process registry unavailable'
        return registry.kill(_pid(pid))

    def process_write(pid: str, text: str) -> str:
        """Write text to the stdin of an interactive shell session."""
        if registry is None:
            return 'process registry unavailable'
        return registry.write(_pid(pid), text)

    def process_read(pid: str) -> str:
        """Read output produced by an interactive session since last read."""
        if registry is None:
            return 'process registry unavailable'
        session = registry.sessions.get(_pid(pid))
        if session is None:
            return (
                f'pid {pid} is not an interactive session of this agent; '
                'use process_list to see known processes.'
            )
        out = session.read_new()
        record = registry.poll(_pid(pid))
        status = record['status'] if record else 'unknown'
        return f'[{status}]\n{out}' if out or status != 'running' else (
            out or '[no new output]')

    async def wait_for(pid: str = '', ci: str = '', timeout: int = 600) -> str:
        """Wait until a process or a CI run has ended; returns the moment it does.

        `pid` is a process this session started (see `process_list`). `ci` is a
        GitHub Actions run id, a run URL, or a branch name (its latest run).
        `timeout` is the longest wait in seconds: default 600, at most 1800. On
        a timeout it says what is still running and kills nothing. Use this
        instead of a shell sleep that polls: it costs one call and returns as
        soon as the thing ends.
        """
        if not pid and not ci:
            raise ModelRetry(
                'wait_for needs pid=... (a process from process_list) or '
                'ci=... (a run id, run URL or branch) - nothing to wait for'
            )
        waited = max(1, min(int(timeout), MAX_SHELL_TIMEOUT_SECONDS))
        if pid:
            return await _wait_for_process(registry, pid, waited)
        return await _wait_for_ci(workdir, ci, waited)

    return FunctionToolset([
        shell, process_list, process_poll, process_kill,
        process_write, process_read, wait_for,
    ])


async def _wait_for_process(
    registry: ProcessRegistry | None, pid: str, timeout: int,
) -> str:
    """`wait_for(pid=...)`: poll the registry until the process has ended (#502).

    Polling the registry rather than the OS handle is what makes this end the
    moment `run_captured` has recorded the exit; nothing is killed here.
    """
    if registry is None:
        return 'process registry unavailable'
    started = time.monotonic()
    deadline = started + timeout
    while True:
        record = registry.poll(_pid(pid))
        if record is None:
            return (
                f'pid {pid} was not registered by this session; use '
                'process_list to see known processes.'
            )
        if record['status'] != 'running':
            break
        if time.monotonic() >= deadline:
            return (
                f'pid {pid} is still running after {timeout}s '
                f'({record["command"]}); it was left running.'
            )
        await asyncio.sleep(0.5)
    elapsed = time.monotonic() - started
    tail = ''
    session = registry.sessions.get(_pid(pid))
    if session is not None:
        out = session.read_new()
        if out:
            tail = '\n' + out[-4000:]
    return (
        f'pid {pid} {record["status"]} after {elapsed:.0f}s, exit code '
        f'{record.get("exit_code")}{tail}'
    )


async def _ci_run_id(workdir: Path, ref: str) -> tuple[str | None, str]:
    """Resolve a run id, URL or branch to the run id - and an error to show."""
    text = (ref or '').strip()
    if text.isdigit():
        return text, ''
    if '/actions/runs/' in text:
        tail = text.rstrip('/').rsplit('/', 1)[-1]
        if tail.isdigit():
            return tail, ''
    cap = await run_captured(
        ['gh', 'run', 'list', '--branch', text, '--limit', '1',
         '--json', 'databaseId'],
        cwd=workdir, timeout=60,
    )
    if cap is None:
        return None, f'gh run list timed out for branch {text!r}'
    if cap.code == -1 and 'spawn failed' in cap.stderr:
        return None, ('gh is not installed - waiting on CI needs the GitHub '
                      'CLI (https://cli.github.com).')
    if cap.code != 0:
        return None, f'gh run list failed: {cap.combined[:400]}'
    try:
        runs = json.loads(cap.stdout or '[]')
    except ValueError:
        return None, f'gh run list gave no JSON: {cap.combined[:400]}'
    if not runs:
        return None, f'no CI run found for branch {text!r}'
    return str(runs[0].get('databaseId')), ''


async def _wait_for_ci(workdir: Path, ref: str, timeout: int) -> str:
    """`wait_for(ci=...)`: poll a CI run until it is completed (#502).

    One call instead of a `Start-Sleep` loop: the loop that cost 584 minutes
    in a month of traces cost that because the wait was written in the shell.
    """
    run_id, problem = await _ci_run_id(workdir, ref)
    if run_id is None:
        return problem
    started = time.monotonic()
    deadline = started + timeout
    while True:
        cap = await run_captured(
            ['gh', 'run', 'view', run_id, '--json',
             'status,conclusion,displayTitle,headSha'],
            cwd=workdir, timeout=60,
        )
        if cap is None:
            return f'gh run view {run_id} timed out'
        if cap.code == -1 and 'spawn failed' in cap.stderr:
            return ('gh is not installed - waiting on CI needs the GitHub CLI '
                    '(https://cli.github.com).')
        data: dict = {}
        try:
            data = json.loads(cap.stdout or '{}')
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        status = str(data.get('status') or '')
        if status == 'completed':
            elapsed = time.monotonic() - started
            return (
                f'run {run_id} completed: {data.get("conclusion")} '
                f'after {elapsed:.0f}s'
                + (f' - {data.get("displayTitle")}' if data.get('displayTitle')
                   else '')
            )
        if time.monotonic() >= deadline:
            return (
                f'run {run_id} is still {status or "unknown"} after {timeout}s'
                + (f' ({data.get("displayTitle")})' if data.get('displayTitle')
                   else '')
            )
        await asyncio.sleep(5)


def _pid(raw: str) -> int:
    """Parse a pid tool argument; 0 marks invalid (never a live pid)."""
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}


def _register_new_renders(workdir: Path, started: float, on_render: Callable[[str], None]) -> None:
    """Report image files created/modified since `started` (best-effort).

    A render-producing command (screenshot, pixel gate) must surface its
    output; scanning for fresh images after the command is the cheapest
    reliable hook. Failures here never fail the command itself.

    An *artifact* scan, not a source walk: a side venv or node_modules tree is
    still noise, but `.scratch` is where the screenshot usually lands, so the
    shared rule runs with `keep=ARTIFACT_KEEP` (#374).
    """
    import logging

    logger = logging.getLogger(__name__)
    try:
        for p in workdir.rglob('*'):
            if not p.is_file() or p.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            if skip_parts(p.relative_to(workdir), keep=ARTIFACT_KEEP):
                continue
            if p.stat().st_mtime >= started:
                on_render(p.relative_to(workdir).as_posix())
    except OSError as exc:
        logger.warning('render capture scan failed: %s', exc)


class _UsageTotals(NamedTuple):
    """Token/request counts, either as a snapshot or as a delta between two."""

    requests: int
    input_tokens: int
    output_tokens: int
    cost: float | None = None


def _usage_totals(usage) -> _UsageTotals:
    """Snapshot the numeric fields we bill and report."""
    return _UsageTotals(
        requests=getattr(usage, 'requests', 0) or 0,
        input_tokens=getattr(usage, 'input_tokens', 0) or 0,
        output_tokens=getattr(usage, 'output_tokens', 0) or 0,
        cost=None if getattr(usage, 'cost', None) is None
        else float(usage.cost),
    )


def _usage_delta(before: _UsageTotals, after) -> _UsageTotals:
    """What *this delegation* spent, not what the session has spent so far.

    #519: a delegated run's `usage` is its own `RunUsage`, so this is now a
    read of that accumulator (the snapshot before the run is zero). It stays
    as the one place that difference is computed, so a caller holding a
    cumulative accumulator still bills only its own slice.
    """
    now = _usage_totals(after)
    return _UsageTotals(
        requests=now.requests - before.requests,
        input_tokens=now.input_tokens - before.input_tokens,
        output_tokens=now.output_tokens - before.output_tokens,
        cost=None if now.cost is None else now.cost - (before.cost or 0.0),
    )


def _new_delegation_id() -> str:
    return 'dlg-' + uuid.uuid4().hex[:8]


#: Refusals in a row before a profile is called out (PRD #4 metric 6).
_LOSING_STREAK = 3


def _model_label(model) -> str:
    return str(getattr(model, 'model_name', model))


async def _head_sha(worktree: Path) -> str:
    cap = await run_captured(['git', 'rev-parse', 'HEAD'], cwd=worktree,
                             timeout=60)
    return cap.stdout.strip() if cap and cap.code == 0 else 'HEAD'


#: What a child's diff is taken over: the whole tree minus bytecode, which is
#: not a change and, being binary, would make the patch unappliable.
_DIFF_SCOPE = ['--', '.', ':(exclude,glob)**/__pycache__/**']


async def _restore_base_endings(worktree: Path, base_sha: str) -> list[str]:
    """Undo a wholesale line-ending conversion in the child's own files (#520).

    A child has a shell, and on Windows any text-mode write there - `python -c
    open(p,'w')`, PowerShell `Set-Content`/`>`, a here-string - turns every LF
    of the written text into CRLF (probe: `python -c
    "open('t.txt','w').write('a\\nb\\n')"` writes b'a\\r\\nb\\r\\n'). The file's
    content is unchanged, so `git diff` then reports every line replaced and
    the returned patch is a whole-file rewrite.

    A file is repaired only when the base blob has no CR at all, the copy on
    disk contains CRLF, and the copy has no bare LF (so it is not a mixed file
    someone means to have). Returns the rewritten paths.
    """
    listing = await run_captured(
        ['git', 'diff', '--name-only', '-z', base_sha, *_DIFF_SCOPE],
        cwd=worktree, timeout=60)
    if not listing or listing.code != 0:
        return []
    repaired: list[str] = []
    for rel in (name for name in listing.stdout.split('\0') if name):
        target = worktree / rel
        if not target.is_file():
            continue
        try:
            current = target.read_bytes()
        except OSError:
            continue
        if b'\r\n' not in current:
            continue
        if b'\n' in current.replace(b'\r\n', b''):
            continue  # mixed endings in the copy: not a text-mode rewrite
        base = await run_captured(
            ['git', 'show', f'{base_sha}:{rel}'], cwd=worktree, timeout=60)
        if not base or base.code != 0 or '\r' in base.stdout:
            continue  # no base blob, or a base that already carried CR
        try:
            text = current.replace(b'\r\n', b'\n').decode('utf-8')
        except UnicodeDecodeError:
            continue
        _atomic_write(target, text)
        repaired.append(rel)
    if repaired:
        logging.getLogger('codingdude.tools').warning(
            'line endings restored to the base file (LF): %s',
            ', '.join(repaired))
    return repaired


async def _worktree_patch(worktree: Path, base_sha: str) -> str:
    """Everything the child changed since `base_sha`, as git wrote it (#483).

    Byte for byte: a patch is a format, and stripping its last newline makes
    git call it corrupt. stdout only: git's line-ending warnings go to stderr.
    Against the commit the worktree started from, so work the child staged or
    committed is in it. Bytecode is not a change, and as a binary file it
    would make the whole patch unappliable.

    #520: a text-mode write in the child's own shell converts an LF file to
    CRLF, so `_restore_base_endings` puts the base file's endings back first:
    the diff is then the change the child made, not every line of the file.
    """
    await _restore_base_endings(worktree, base_sha)
    # intent-to-add so newly created files appear in the diff
    await run_captured(['git', 'add', '-N', '-A'], cwd=worktree, timeout=60)
    cap = await run_captured(
        ['git', 'diff', '--no-color', '--no-ext-diff', base_sha, *_DIFF_SCOPE],
        cwd=worktree, timeout=60)
    return cap.stdout if cap and cap.code == 0 else ''


#: R111 DE-3 (REQ-12): how many delegation hops a run may take, counted from
#: the main agent (depth 0). One hop — a subagent that calls `delegate` is
#: refused with a named reason. A module constant, not a config value: the
#: one-hop rule is a control, so a config edit cannot silently make depth
#: unbounded.
MAX_DEPTH = 1


def build_delegation_toolset(
    workdir: Path,
    subagent_model,
    thinking: ThinkingSetting | None = None,
    *,
    delegation_config=None,
    emitter=None,
    db=None,
    session_id: str = '',
    approvals=None,
    config=None,
    model_resolver=None,
    spend_ledger=None,
    depth: int = 0,
    grader=None,
    run_id: str | None = None,
) -> FunctionToolset:
    """The `delegate` tool: spawn a read-only Subagent on the cheap model.

    Subagents never see shell/delegation tools, and edit tools only for a coding
    task inside their own worktree, so Delegation can't route around Approval
    tiers. R13: the subagent's tools are rooted
    at a fresh git worktree (torn down afterwards), the run is bracketed by
    DELEGATION_STARTED/COMPLETED trace events, bounded by the configured
    request budget, and billed to the parent session.

    DE-7a (#298): `delegate(task, function=...)` staffs the session from
    the cognitive-function registry — the profile's model + thinking
    (resolution chain: explicit -> subagent -> main), its overlay on the
    instructions, and its registry-locked tool policy (only 'web' extends
    the read-only base; shell/edit stay ungrantable by config).
    `config` is the run's Config (function profiles live in
    models.functions); `model_resolver` turns a profile model name into a
    pydantic-ai Model — None uses the engine's `_model_from_name` seam
    (lazy import, the worker #212 precedent; tests inject a stub).

    R93-A: `ctx` is pydantic-ai's run context, so it is the first parameter
    and is absent from the model-visible schema. The subagent keeps its own
    message history — it never sees the parent conversation, which is the
    documented shape for delegation — and #519 gives it its own `usage`
    accumulator with a request budget of `[delegation].max_requests` per job,
    so jobs running at the same time do not spend one budget between them.
    Its spend is added to the run's accumulator when it ends, so delegated
    requests and tokens still count against the run that caused them and the
    session's cost and token ceilings still bind.

    `spend_ledger` (a `delegation.DelegatedSpend`) records each delegation's
    slice so the run's own usage row can be charged the remainder; without it
    the same spend lands in two rows and `session_usage` double-counts it.

    `grader` (an `evaluator.WorkEvaluator`) grades what `delegate_many`
    assembled; without one the summary says it was not graded.
    """
    from .config import DelegationConfig

    cfg = delegation_config or DelegationConfig()
    # R111 DE-5 (#482): returned delegations are kept for `apply_delegation`,
    # run-scoped - the patch is a decision seconds old, and a stale one is
    # worse than an absent one (tech design #8 §4.3).
    from .apply import DelegationLedger

    ledger = DelegationLedger()
    # R111 DE-4 (#481): fan-out plans are run-scoped and in memory, for the
    # same reason the ledger is - a plan is a decision seconds old, and a
    # stale plan is worse than an absent one (tech design #8 §4.3).
    from .partition import PlanRegistry

    registry = PlanRegistry()

    def _emit(event: dict) -> None:
        if emitter is not None:
            emitter(event)

    def _bill(usage, function_name: str | None, model: str) -> None:
        # Delegations are real spend: attribute to the parent Session (H6).
        # The ledger takes the slice regardless of whether a row can be
        # written, so the parent's own row is always charged the remainder.
        if spend_ledger is not None:
            spend_ledger.add(usage)
        if db is None or not session_id:
            return
        try:
            cost = getattr(usage, 'cost', None)
            db.record_usage(
                session_id,
                model=model,
                requests=getattr(usage, 'requests', 0) or 0,
                input_tokens=getattr(usage, 'input_tokens', 0) or 0,
                output_tokens=getattr(usage, 'output_tokens', 0) or 0,
                cost_usd=float(cost) if cost is not None else None,
                function_name=function_name,
            )
        except Exception:  # noqa: BLE001 - accounting must never fail a run
            import logging

            logging.getLogger(__name__).warning(
                'delegation usage recording failed for session %s',
                session_id, exc_info=True,
            )

    def _refused(event: str, reason: 'RefusalReason', **facts) -> None:
        """Every refusal is named from the one closed set (REQ-14)."""
        _emit({'type': event, 'reason': reason, **facts})

    def _record_outcome(result: DelegationResult, write: bool,
                        seconds: float | None = None) -> None:
        """REQ-11: which profile and model, and did it come back at all."""
        if db is None or not session_id:
            return
        from .execution import ExecutionStore

        try:
            db.record_delegation_outcome(
                session_id, delegation_id=result.delegation_id,
                function=result.function, model=result.model,
                brief_kind='coding' if write else 'research',
                status=result.status, run_id=run_id,
                attempt_id=ExecutionStore(
                    db, str(workdir)).live_attempt(session_id),
                seconds=seconds, **result.spend)
        except Exception:  # noqa: BLE001 - bookkeeping must never fail a run
            logging.getLogger(__name__).warning(
                'delegation outcome not recorded for %s', result.delegation_id,
                exc_info=True)

    def _decided(verdict: 'ApplyVerdict') -> None:
        """A return was validated: record its fate, and name a refusal."""
        from .outcomes import refusal_reason

        if db is not None:
            try:
                db.record_delegation_verdict(
                    verdict.delegation_id, verdict.reason, verdict.accepted)
            except Exception:  # noqa: BLE001 - as above
                logging.getLogger(__name__).warning(
                    'delegation verdict not recorded for %s',
                    verdict.delegation_id, exc_info=True)
        if not verdict.accepted:
            _refused('APPLY_REFUSED', refusal_reason(verdict.reason),
                     delegation_id=verdict.delegation_id,
                     verdict=verdict.reason, detail=verdict.detail)

    def _losing_streak(function: str | None, models: set[str]) -> str:
        """A profile whose returns keep being refused, said out loud (REQ-11)."""
        if db is None:
            return ''
        return ''.join(
            f"\n\nWarning: the last {r['rejected_in_a_row']} returns in a row "
            f"were refused from {function or 'the default subagent'} on "
            f"{r['model']}. Consider another profile, or do this work yourself."
            for r in db.delegation_track_record()
            if r['function'] == function and r['model'] in models
            and r['rejected_in_a_row'] >= _LOSING_STREAK)

    def _resolve_profile_model(name: str):
        if model_resolver is not None:
            return model_resolver(name)
        from .engine import _model_from_name

        return _model_from_name(
            name, config.models.fallback_base_url, config.providers)

    def _staff(function: str | None) -> tuple[Any, Any, str | None, list]:
        """The (model, thinking, overlay, extra toolsets) a child runs with."""
        # DE-7a: resolve the function profile before any spend. An unknown
        # function is a ModelRetry so the agent can correct itself; a known
        # one replaces the model/thinking for this session only.
        session_model = subagent_model
        session_thinking = thinking
        overlay: str | None = None
        extra_toolsets: list = []
        if function is not None:
            from .functions import FUNCTIONS, function_spec, resolve_function_config

            spec = function_spec(function)
            if spec is None or config is None:
                raise ModelRetry(
                    f'unknown function {function!r}; the fixed registry is '
                    + ', '.join(sorted(FUNCTIONS))
                    + ' (main is the session owner, not a delegation role)'
                )
            # R114: `main` is the session's own role, never a child's. Its
            # registry entry lists shell/edit/delegation, so a delegate that
            # could name it would route around the read-only contract (R13).
            if function == 'main':
                raise ModelRetry(
                    "function 'main' is the session's own role and cannot be "
                    'delegated; choose a specialist role instead'
                )
            resolved = resolve_function_config(config, function)
            if resolved is None:  # pragma: no cover - spec exists => resolves
                raise ModelRetry(f'function {function!r} has no model')
            model_name, thinking_str = resolved
            session_model = _resolve_profile_model(model_name)
            from .capabilities import thinking_setting

            profile_thinking = thinking_setting(session_model, thinking_str)
            if profile_thinking is not None:
                session_thinking = profile_thinking
            if 'web' in spec.tool_policy:
                extra_toolsets.append(build_web_toolset())
            overlay = spec.overlay
        return session_model, session_thinking, overlay, extra_toolsets

    def _depth_refusal(task: str, function: str | None) -> str:
        """R111 DE-3 (REQ-12): one hop, as a control. A child that gets this
        toolset at depth >= MAX_DEPTH is refused by name instead of running -
        the rule does not rest on nobody handing the child the tool."""
        _refused('DELEGATION_REFUSED', 'depth', depth=depth,
                 max_depth=MAX_DEPTH, task=task[:200], function=function)
        return (
            f'Refused: delegation depth {depth} is at the one-hop limit '
            f'(MAX_DEPTH={MAX_DEPTH}). A subagent may not delegate - do '
            'the work with the tools you have, or return what you found '
            'so the parent can split it.'
        )

    async def delegate(ctx: RunContext[Any], task: str, write: bool = False,
                       function: str | None = None,
                       files_in_scope: list[str] | None = None,
                       acceptance: str = '',
                       partition: str = '',
                       forbidden: list[str] | None = None,
                       evidence_required: list[str] | None = None,
                       branch: str = '',
                       worktree: str = '') -> str:
        '''Delegate a task to a subagent on the configured subagent model.

        write=false: read-only research. write=true: a coding task in its own
        git worktree whose diff comes back for review - it must name
        files_in_scope (or state the partition its boundary derives from), and
        acceptance is the command that proves the work.

        `branch` runs the child in a worktree holding that existing branch and
        leaves it there; `worktree` runs it in that existing worktree (a name
        under .codingdude-worktrees/ or an absolute path) and leaves it there;
        neither makes a fresh worktree and tears it down as before.'''
        if depth >= MAX_DEPTH:
            return _depth_refusal(task, function)
        from pydantic_ai.usage import RunUsage

        from .delegation import fanout_share

        delegation_id = _new_delegation_id()
        started = time.monotonic()
        # #519: the child spends on its OWN accumulator, so its request budget
        # (`cfg.max_requests`) is neither shared with the parent nor with a
        # sibling delegation running at the same time. The spend is added to
        # the run's accumulator when the child ends, so the session's cost and
        # token ceilings still bind the whole run (see _run_child's `usage`).
        #
        # What the child may still reach of each session ceiling is the
        # REMAINDER (`fanout_share(..., 1)`), not the absolute limit: with a
        # counter of its own a child given the absolute limit could spend the
        # whole ceiling on top of what the session already spent. Two sibling
        # delegations in one turn each take the remainder as measured when they
        # start, so the ceiling can be overshot by a concurrent pair;
        # ponytail: no shared lock across concurrent children, add one when
        # the overshoot is observed in a run.
        child_usage = RunUsage()
        try:
            remaining = fanout_share(ctx.usage_limits, ctx.usage, 1)
        except ValueError as exc:
            _refused('DELEGATION_REFUSED', 'budget-exhausted', detail=str(exc))
            raise ModelRetry(f'budget-exhausted: {exc}') from exc
        try:
            try:
                text, _ = await _run_child(
                    child_usage, remaining, delegation_id, task,
                    write=write, function=function,
                    files_in_scope=files_in_scope, acceptance=acceptance,
                    partition=partition, forbidden=forbidden,
                    evidence_required=evidence_required, branch=branch,
                    worktree=worktree)
            finally:
                ctx.usage.incr(child_usage)
        except ModelRetry:
            raise  # refused before it ran: the agent is asked to correct itself
        except Exception as exc:
            _record_outcome(
                _dead_child(delegation_id, function, exc,
                            _usage_totals(child_usage)), write,
                time.monotonic() - started)
            raise
        return text

    def _dead_child(delegation_id: str, function: str | None, exc: Exception,
                    spent) -> DelegationResult:
        from .delegation_result import assemble_result
        from .errors import failure_text

        return assemble_result(
            delegation_id=delegation_id, function=function,
            model=_model_label(_staff(function)[0]), status='aborted',
            reason=failure_text(exc),
            spend={'requests': spent.requests, 'input_tokens': spent.input_tokens,
                   'output_tokens': spent.output_tokens, 'cost_usd': spent.cost})

    async def _run_child(
        usage, usage_limits, delegation_id: str, task: str, *,
        write: bool = False,
        function: str | None = None,
        files_in_scope: list[str] | None = None,
        acceptance: str = '',
        partition: str = '',
        forbidden: list[str] | None = None,
        evidence_required: list[str] | None = None,
        branch: str = '',
        worktree: str = '',
        bill: bool = True,
        fanned_out: bool = False,
    ) -> tuple[str, DelegationResult]:
        """One child, from brief to envelope: what the model reads, and the
        same as data. `usage` is the child's OWN accumulator (#519), so its
        request budget is `cfg.max_requests` whether it runs alone or beside
        other jobs; the caller adds that spend to the run's accumulator. A
        fan-out bills its children itself (`bill=False`). The acceptance of a
        fan-out is written for the whole plan, so it briefs the child but does
        not judge its unit."""
        from pydantic_ai import Agent
        from pydantic_ai.exceptions import UsageLimitExceeded
        from pydantic_ai.settings import ModelSettings

        from .capabilities import will_think
        from .child_run import child_guards, run_child, said_so_far
        from .delegation import (
            CodingBrief,
            brief_prompt,
            build_brief,
            child_usage_limits,
            coding_brief_is_scoped,
            coding_brief_prompt,
            delegate_span_name,
            delegation_abort_message,
        )
        from .delegation_result import (
            assemble_result,
            has_result_block,
            patch_files,
            render_envelope,
            result_block_instruction,
        )
        from .prompts import load_prompt
        from .ruff_check import MAX_SHOWN, new_findings
        from .sandbox import exec_in_sandbox_dir, prepare_child_env
        from .worktrees import delegation_worktree

        started = time.monotonic()
        staff = _staff(function)
        session_model, session_thinking, overlay, extra_toolsets = staff
        model_label = _model_label(session_model)

        def _refusal(reason: str) -> tuple[str, DelegationResult]:
            """A refusal is an envelope too (R111 DE-2): status `refused`, the
            reason in its own field, nothing spent. A prose refusal would be
            the one return the parent has to parse by eye."""
            refused = assemble_result(
                delegation_id=delegation_id, function=function,
                model=model_label, status='refused', reason=reason,
                files_in_scope=files_in_scope if write else None,
                forbidden=forbidden or (),
            )
            return render_envelope(refused), refused

        if write and approvals is None:
            return _refusal(
                'no-approval-policy: write delegations require an approval '
                'policy (none configured for this session)'
            )
        # R111 DE-2 (#479, REQ-1): a coding delegation carries a brief, and a
        # brief with no boundary is refused before any spend. Checked here,
        # ahead of the worktree and the run, so a refusal costs nothing.
        if write and not coding_brief_is_scoped(files_in_scope or [], partition):
            _refused('DELEGATION_REFUSED', 'unscoped-brief',
                     delegation_id=delegation_id, task=task[:200],
                     function=function)
            return _refusal(
                'unscoped-brief: a write delegation must name files_in_scope '
                '(the files this specialist may touch) or state a partition '
                '(the derivation of the boundary). An unbounded coding brief '
                'is how a fan-out produces a diff nobody asked for.'
            )
        from contextlib import contextmanager

        from .worktrees import WorktreeError, branch_worktree, existing_worktree

        @contextmanager
        def _kept(path: Path):
            yield path, True

        sandbox_name = 'delegation-' + uuid.uuid4().hex[:8]
        named_branch = ''
        if worktree:
            try:
                copy_cm = _kept(existing_worktree(workdir, worktree))
            except WorktreeError as exc:
                return _refusal(str(exc))
        elif branch:
            try:
                copy_cm = _kept(branch_worktree(workdir, branch))
                named_branch = branch
            except WorktreeError as exc:
                return _refusal(str(exc))
        else:
            # No git history or a name clash leaves the child unisolated, said so.
            copy_cm = delegation_worktree(workdir, sandbox_name)
        with copy_cm as (agent_workdir, isolated):
            if (write and (branch or worktree)
                    and Path(agent_workdir).resolve() == Path(workdir).resolve()):
                return _refusal(
                    f'refused: a write delegation cannot run in this session\'s own workdir ({Path(agent_workdir).resolve()}); give it its own branch or worktree'
                )
            copy_label = (f'branch {named_branch} at {agent_workdir}'
                          if named_branch else f'worktree {agent_workdir}')
            base_sha = await _head_sha(agent_workdir) if isolated else 'HEAD'
            if write and isolated:
                # best-effort: exec falls back to PATH. Off the loop, so the
                # children of a fan-out do not queue behind each other's venv.
                await asyncio.to_thread(prepare_child_env, agent_workdir)
            brief = build_brief(task, agent_workdir, cfg.max_requests)
            # R111 DE-2 (#479): the coding path gets its own brief and its own
            # instructions; the research path is untouched. One branch, so the two
            # prompts cannot silently drift into one another.
            if write:
                run_input = coding_brief_prompt(CodingBrief(
                    task=task,
                    files_in_scope=list(files_in_scope or []),
                    acceptance=acceptance,
                    partition=partition,
                    forbidden=list(forbidden or []),
                    evidence_required=list(evidence_required or []),
                    budget=cfg.max_requests,
                    symbols=brief.symbols,
                    contract=brief.contract,
                    contract_source=brief.contract_source,
                ))
                instruction_prompt = 'delegation-coding'
            else:
                run_input = brief_prompt(brief)
                instruction_prompt = 'delegation'
            # #519: `usage` is the child's OWN accumulator, so its request
            # budget starts from zero (`child_usage_limits` caps it by
            # `cfg.max_requests` and by whatever the caller left of the
            # session's ceilings), and its bill is what that accumulator holds.
            usage_before = _usage_totals(usage)
            used_requests = usage_before.requests
            _emit({'type': 'DELEGATION_STARTED', 'task': task[:200],
                   'isolated': isolated, 'delegation_id': delegation_id,
                   'write': write, 'function': function,
                   'brief_symbols': len(brief.symbols),
                   'has_contract': brief.contract is not None})
            settings: ModelSettings = ModelSettings(timeout=300)
            if session_thinking is not None:
                settings['thinking'] = session_thinking

            async def exec_in_sandbox(command: str) -> str:
                '''Run one shell command inside this delegation's isolated
                sandbox worktree (its own branch; the main tree is untouched).
                Changes you make here come back to the parent as a diff.'''
                return await exec_in_sandbox_dir(
                    workdir, sandbox_name, command, approvals)

            def outside_the_brief(path: str) -> str | None:
                """Said at the edit, not after the run, when the whole patch
                would be refused for it."""
                from .delegation_result import scope_violations

                if not scope_violations([path], files_in_scope or None,
                                        forbidden or ()):
                    return None
                return (f'{path} is outside the brief: this work may change '
                        + (', '.join(files_in_scope or ()) or partition)
                        + '. Put what else is needed in could_not_do.')

            # Its edits stay in its own copy, so no approval is routed around.
            # Without one there is nothing it may write to.
            toolsets: list = [build_toolset(
                agent_workdir, read_only=not (write and isolated),
                approvals=approvals, refuse_edit=outside_the_brief)]
            from .ast_tools import navigation

            toolsets.append(navigation(agent_workdir))
            toolsets.extend(extra_toolsets)
            # DE-3 (REQ-12): the child's own toolset assembly runs one hop deeper.
            # With MAX_DEPTH = 1 nothing is appended here - the one-hop rule holds
            # by the refusal guard at the top of `delegate`, not by the omission
            # of the tool. Raising MAX_DEPTH makes the child's delegation toolset
            # appear at `depth + 1`, so depth propagates instead of silently
            # resetting to 0.
            if depth + 1 < MAX_DEPTH:
                toolsets.append(build_delegation_toolset(
                    workdir, subagent_model, thinking=thinking,
                    delegation_config=delegation_config,
                    emitter=emitter, db=db, session_id=session_id,
                    approvals=approvals, config=config,
                    model_resolver=model_resolver,
                    spend_ledger=spend_ledger, depth=depth + 1,
                ))
            if write:
                from pydantic_ai.toolsets import FunctionToolset as _FTS

                toolsets.append(_FTS([exec_in_sandbox]))
            # R25: sub-agents get the same error-feedback seam as the main agent.
            from codingdude.tool_errors import error_feedback_toolset

            toolsets = [error_feedback_toolset(toolsets)]
            # #502: the same read-once rule the main agent gets.
            from codingdude.read_dedup import read_dedup_toolset

            toolsets = [read_dedup_toolset(toolsets)]
            # R93-A: the operator kill-switch must be observed inside a delegation
            # too — otherwise AGENT_STOP goes unseen for the whole delegated run.
            # Applied OUTSIDE error feedback so `OperatorHalt` escapes unconverted
            # to the engine's halted-outcome handler, matching the main agent's
            # ordering in engine._assemble_agent.
            from .operator_files import OperatorHalt, operator_files_toolset

            toolsets = [operator_files_toolset(toolsets, workdir)]
            instructions = load_prompt(instruction_prompt)
            if overlay:
                instructions += '\n\n' + overlay
            # R91 #338: one-shot cache profile — every delegation re-sends the
            # same long brief/instructions with a different task, so only the
            # prefix is worth caching.
            models = getattr(config, 'models', None)
            thinks = will_think(session_model, session_thinking)
            run_input += '\n\n' + result_block_instruction()
            delegation_caps = cache_capabilities(models, ONE_SHOT)
            delegation_caps += await child_guards(
                models, session_model, toolsets, instructions + run_input,
                thinking=session_thinking)
            # R94-A (#345): the span names the function that ran it, so a slow or
            # expensive delegation is identified rather than guessed at. One helper
            # feeds both the Agent name and the DELEGATION_COMPLETED event, so the
            # trace and the event cannot drift into two vocabularies.
            span_name = delegate_span_name(function)
            from .run_pipeline import TOOL_RETRIES

            sub_agent: Agent = Agent(
                name=span_name,
                model=session_model,
                instructions=instructions,
                toolsets=toolsets,
                model_settings=settings,
                capabilities=delegation_caps,
                # #502: the main agent's tool-retry budget, not pydantic-ai's
                # default of 1 - a child hit the same deterministic edit
                # failures (gate findings, stale reads) and stopped on the
                # first one.
                retries=TOOL_RETRIES,
            )
            sandbox_diff: str | None = None
            limits = child_usage_limits(
                used_requests,
                # A real `RunContext` field (pydantic-ai 2.68). Accessed directly,
                # not via getattr: a silent None here would drop the run's own
                # cost/token ceiling on every delegation (R94-B #346).
                usage_limits,
                cfg.max_requests,
                used_cost=usage_before.cost,
                max_cost_usd=cfg.max_cost_usd,
            )
            result = None
            aborted = False
            abort_reason: str | None = None
            output, unrepaired = '', []
            # #502: every message the child produced, so a delegation aborted
            # at its request budget can still return what it found.
            seen: list = []

            async def _ask(prompt: str, history: list | None = None):
                return await run_child(
                    sub_agent, prompt, usage=usage, usage_limits=limits,
                    thinking=thinks, message_history=history, seen=seen,
                    on_retry=lambda exc: _emit({
                        'type': 'DELEGATION_RETRY',
                        'delegation_id': delegation_id,
                        'reason': f'{type(exc).__name__}: {exc}',
                        'thinking': 'off' if thinks else 'unchanged'}),
                )

            async def _ruff(repaired: bool) -> list[str]:
                files = patch_files(await _worktree_patch(agent_workdir, base_sha))
                found = await asyncio.to_thread(
                    new_findings, agent_workdir, base_sha, files)
                if found is not None:
                    _emit({'type': 'RUFF_CHECK', 'delegation_id': delegation_id,
                           'after_repair': repaired, 'findings': found})
                return found or []

            try:
                result = await _ask(run_input)
                output = str(result.output)
                if write and isolated and (unrepaired := await _ruff(False)):
                    # Once: what it cannot repair is the parent's to know.
                    try:
                        fixed = str((await _ask(
                            'ruff finds this in your change, and not before it:\n'
                            + '\n'.join(unrepaired[:MAX_SHOWN])
                            + '\nRepair it, then give your complete final answer '
                            'again.', result.all_messages())).output)
                        if has_result_block(fixed) or not has_result_block(output):
                            output = fixed
                    except OperatorHalt:
                        raise
                    except Exception:  # noqa: BLE001 - the work itself is done
                        logging.getLogger(__name__).warning(
                            'subagent %s did not finish the ruff repair',
                            delegation_id, exc_info=True)
                    unrepaired = await _ruff(True)
            except UsageLimitExceeded as exc:
                # The spend of an aborted delegation is still real: fall
                # through to the shared billing/trace path below instead of
                # returning early (it used to vanish from both). Keep the
                # library's message: it names the limit that actually fired
                # ("...would exceed the `cost_limit` of 0.75"), which is
                # exactly what the operator needs (R94-B #346).
                aborted = True
                abort_reason = str(exc)
                # #502: the request budget ran out mid-way - hand the parent
                # what the child had said, instead of an empty return.
                output = said_so_far(seen)
            if not aborted and write and isolated:
                sandbox_diff = await _worktree_patch(agent_workdir, base_sha)
        # The accumulator holds the spend either way; `result.usage` is the
        # same object, so reading it here covers the aborted path.
        spent = _usage_delta(usage_before, usage)
        if bill:
            _bill(spent, function, model_label)
        _emit({
            'type': 'DELEGATION_COMPLETED',
            'isolated': isolated,
            'delegation_id': delegation_id,
            'write': write,
            'function': function,
            'span': span_name,
            'aborted': aborted,
            'requests': spent.requests,
            'input_tokens': spent.input_tokens,
            'output_tokens': spent.output_tokens,
            'cost_usd': spent.cost,
        })
        def _result(*, status, child_output: str = '', diff: str = '',
                    reason: str | None = None) -> DelegationResult:
            """The return envelope (R111 DE-1): wrapper facts + child report.

            Built here, after billing, so `spend` is the delegation's own
            slice and the envelope is present on every path - including an
            abort, which the main agent must be able to read as data.
            """
            return assemble_result(
                delegation_id=delegation_id,
                function=function,
                model=model_label,
                child_output=child_output,
                status=status,
                diff=diff,
                spend={
                    'requests': spent.requests,
                    'input_tokens': spent.input_tokens,
                    'output_tokens': spent.output_tokens,
                    'cost_usd': spent.cost,
                },
                reason=reason,
                tree=copy_label,
                # DE-2: the brief's boundary is what makes a scope violation
                # checkable; a research delegation declares no scope, so only
                # the coding path passes one.
                files_in_scope=files_in_scope if write else None,
                forbidden=forbidden or (),
            )

        if result is None:
            # Only the UsageLimitExceeded path leaves no result — and it is the
            # path where spend is guaranteed, so it bills and traces above like
            # any other delegation before reporting why it stopped.
            message = delegation_abort_message(
                abort_reason, limits, used_requests, cfg.max_requests
            )
            # #502: what it had found before the budget ran out is the only
            # part of an aborted delegation worth anything - return it.
            found = output
            stopped = _result(status='budget', reason=message,
                              child_output=found)
            _record_outcome(stopped, write, time.monotonic() - started)
            body = message
            if found:
                body += ('\n\nWhat it had found before the budget ran out:\n'
                         + found)
            return body + render_envelope(stopped), stopped
        diff = (sandbox_diff or '') if (write and isolated) else ''
        returned = _result(status='returned', child_output=output, diff=diff)
        returned.could_not_do.extend(
            f'ruff: {finding}' for finding in unrepaired[:MAX_SHOWN])
        _record_outcome(returned, write, time.monotonic() - started)
        if write:
            # R111 DE-5 (#482): the returned patch is what `apply_delegation`
            # can land. Recorded with the brief's boundary so the boundary can
            # be checked against the patch when an apply is asked for; a
            # coding delegation that changed nothing is recorded too, so the
            # refusal says "no patch" rather than "unknown id".
            ledger.record(
                delegation_id,
                function=function,
                diff=diff,
                files_in_scope=files_in_scope if write else None,
                forbidden=forbidden or (),
                acceptance='' if fanned_out else acceptance,
                commands=returned.commands,
            )
        return output + render_envelope(returned), returned

    async def _consent(card: str, commands: list[str]) -> None:
        """Ask for what is about to land, then for the commands that prove it.

        DE-6 (#483): those are shell commands like any other, so the apply
        approval does not cover them. Asked while the tree is untouched.
        """
        from .approvals import APPLY_PATTERN, APPROVED

        for command in commands:
            if _is_direct_git_push(command):
                raise ModelRetry(
                    f'the gate `{command}` pushes: a gate proves a change, it '
                    'does not publish one')
        decision = (approvals.decide_apply() if approvals is not None
                    else NEEDS_GATE)
        if decision != APPROVED:
            await _resolve_gate(approvals, card, pattern=APPLY_PATTERN)
        for command in commands:
            tier = (approvals.decide(command) if approvals is not None
                    else NEEDS_GATE)
            if tier != APPROVED:
                await _resolve_gate(approvals, command, always=tier == DENIED)

    async def _land(delegation_id: str, plan_id: str, before_apply=None,
                    gate=None) -> 'ApplyVerdict':
        """Apply one delegation behind its gate, traced."""
        from .apply import apply_delegation as run_apply
        from .approvals import APPROVED
        from .covering import COVER_BUDGET_SECONDS

        _emit({'type': 'APPLY_STARTED', 'delegation_id': delegation_id,
               'plan_id': plan_id})
        verdict = await run_apply(
            ledger, workdir, delegation_id, plan_id=plan_id,
            before_apply=before_apply, gate=gate,
            covering_budget=(config.covering.budget_seconds
                             if config is not None else COVER_BUDGET_SECONDS),
            may_run=lambda command: (approvals is not None
                                     and approvals.decide(command) == APPROVED),
        )
        _emit({
            'type': 'APPLY_COMPLETED',
            'delegation_id': delegation_id,
            'plan_id': plan_id,
            'verdict': verdict.status,
            'reason': verdict.reason,
            'author': verdict.author,
            'files': verdict.files_touched,
            'units': verdict.units,
        })
        _decided(verdict)
        return verdict

    async def apply_delegation(delegation_id: str, plan_id: str = '') -> str:
        '''Apply a returned delegation's diff to this workdir, gated.

        The patch is applied exactly as the delegation returned it - no fuzz,
        no 3-way merge, no hand-merge - with the delegation recorded as its
        author, then the project's gate runs over it: a red gate or a claim
        that does not hold takes it back out. A path outside the brief, or a
        unit another delegation already landed, is refused with the reason
        naming it. `plan_id` is the fan-out plan this change belongs to, when
        there is one.'''
        from .apply import render_verdict

        async def _gate(change, units: list[str], files: list[str],
                        commands: list[str]) -> None:
            """The one gate: asked only after every refusal a tier cannot
            unlock has already been decided (R111 DE-5, ADR #211)."""
            await _consent(
                f'apply_delegation {change.delegation_id} '
                f'({change.function or "delegate"}): '
                + (', '.join(files) or 'no files'), commands)

        return render_verdict(
            await _land(delegation_id, plan_id, before_apply=_gate))

    async def delegate_many(ctx: RunContext[Any], plan_id: str,
                            tasks: list[str], function: str | None = None,
                            acceptance: str = '') -> str:
        '''Run a plan_fanout plan: one subagent per unit, one change back.

        `tasks[i]` is the work for unit i of the plan, whose files that
        subagent alone may touch. They run in parallel, then each return lands
        here one at a time behind the gate; one that turns it red is taken back
        out and named. What landed is graded by a reviewer that built none of
        it. The answer is a single summary with the grade, the evidence and
        the price. `function` (architect, coder, debugger, designer or
        researcher) staffs every subagent. A gate the project
        declares is what every subagent proves its unit with. Without one that
        is `acceptance`: a quick command, never the whole suite, that exits 0
        after every single change.'''
        if depth >= MAX_DEPTH:
            return _depth_refusal('; '.join(tasks), function)
        from pydantic_ai.usage import RunUsage

        from .acceptance import resolve_gate_command
        from .consolidation import Return, consolidate
        from .delegation import fanout_share
        from .operator_files import OperatorHalt, stop_requested

        # Everything that can refuse for free does so before anyone spends.
        plan, refusal = registry.take(plan_id, tasks)
        if plan is None:
            raise ModelRetry(
                f'{refusal}: {plan_id!r} with {len(tasks)} task(s) is not the '
                'current plan. Call plan_fanout, then pass its plan_id and one '
                'task per unit (a plan with verdict `serial` has no plan_id: '
                'do that work yourself)')
        if approvals is None:
            raise ModelRetry('no-approval-policy: write delegations require an '
                             'approval policy (none configured for this session)')
        model_label = _model_label(_staff(function)[0])
        gate = resolve_gate_command(workdir, acceptance)
        if gate is None:
            _refused('DELEGATION_REFUSED', 'red-gate', plan_id=plan_id)
            raise ModelRetry(
                'red-gate: nothing can prove this work. Pass `acceptance`, or '
                'declare [fleet].gate in .codingdude.toml')
        try:
            share = fanout_share(ctx.usage_limits, ctx.usage, len(tasks))
        except ValueError as exc:
            _refused('DELEGATION_REFUSED', 'budget-exhausted', plan_id=plan_id,
                     detail=str(exc))
            raise ModelRetry(f'budget-exhausted: {exc}') from exc
        if share is not None and share.request_limit is not None:
            # #519: a child's request budget is its own allowance, capped by
            # its share of what the session has left - so no job is starved by
            # a sibling and the session's own request ceiling still holds.
            from dataclasses import replace

            share = replace(share, request_limit=min(
                share.request_limit, max(1, int(cfg.max_requests))))
        registry.retire(plan_id)
        await _consent(
            f'delegate_many {plan_id}: {len(tasks)} subagents write in '
            'parallel, then their changes land here: '
            + ', '.join(name for unit in plan.units for name in unit.files)
            + f'. {plan.quote.children_price}',
            [gate.command])

        # Its own accumulator each: snapshots of a shared one would charge a
        # child for whatever its siblings spent meanwhile.
        ids = [_new_delegation_id() for _ in tasks]
        usages = [RunUsage() for _ in tasks]
        slots = asyncio.Semaphore(cfg.max_parallel)

        async def _child(i: int) -> DelegationResult:
            unit = plan.units[i]
            contract = (f'\n\nFrozen interface contract:\n{unit.interface_contract}'
                        if unit.interface_contract else '')
            async with slots:
                _, result = await _run_child(
                    usages[i], share, ids[i], tasks[i] + contract,
                    write=True, function=function,
                    files_in_scope=list(unit.files),
                    # What judges the change when it lands, so the project's own
                    # check wins here too over a suite the main agent named.
                    acceptance=gate.command,
                    partition=(f'unit {i + 1} of {len(tasks)}: '
                               + ', '.join(unit.files)
                               + '. Other specialists own the rest.'),
                    forbidden=[name for other in plan.units if other != unit
                               for name in other.files],
                    bill=False, fanned_out=True)
                return result

        try:
            outcomes = await asyncio.gather(
                *(_child(i) for i in range(len(tasks))), return_exceptions=True)
        finally:
            # In list order, whatever happened: spend is real even when the run
            # is being stopped.
            for usage in usages:
                ctx.usage.incr(usage)
                if usage.requests:
                    _bill(usage, function, model_label)

        returns = []
        for i, outcome in enumerate(outcomes):
            if isinstance(outcome, BaseException):
                if (isinstance(outcome, OperatorHalt)
                        or not isinstance(outcome, Exception)):
                    raise outcome
                # One child's dead endpoint is not the others' failure.
                outcome = _dead_child(ids[i], function, outcome, usages[i])
                _record_outcome(outcome, write=True)
            returns.append(Return(tasks[i], outcome))

        async def _next(delegation_id: str) -> 'ApplyVerdict':
            if stop_requested(workdir):
                raise OperatorHalt('AGENT_STOP: consolidation stopped')
            return await _land(delegation_id, plan_id, gate=gate)

        summary = await consolidate(plan, returns, workdir, gate, _next, _decided)
        if grader is not None and summary.landed:
            summary = await grader.evaluate_consolidation(summary)
            _emit({'type': 'CONSOLIDATION_GRADED', 'plan_id': plan_id,
                   'verdict': summary.grade['verdict'],
                   'findings': len(summary.grade['findings'])})
        return summary.render_markdown() + _losing_streak(
            function, {r.result.model for r in returns if r.result is not None})

    async def plan_fanout(task: str, files: list[str] | None = None) -> str:
        '''Price a fan-out before taking it: derive a disjoint partition.

        Read-only and it spends nothing. Returns the plan as JSON carrying the
        `plan_id` to hand to `delegate_many` - or with no `plan_id` at all
        when the verdict is `serial` (coupled work, or a fan-out that is not
        priced cheaper than staying serial). The verdict weighs your own context;
        `children_tokens` and `children_seconds` are what the subagents themselves
        will take. Every token number is an estimate:
        `chars//4`, tokenizer-free, and labelled as one. `files` defaults to
        the paths the task text names that exist in the workdir.'''
        from .partition import (
            candidate_files,
            plan_partition,
            quote_payload,
            render_plan,
        )

        targets = list(files or []) or candidate_files(task, workdir)
        if not targets:
            return ('plan_fanout needs the files the fan-out would touch: pass '
                    '`files`, or name the paths in the task')
        plan = registry.register(plan_partition(
            task, targets, workdir=workdir, max_parallel=cfg.max_parallel,
            earlier=(db.delegation_outcomes() if db is not None else ()),
            model=_model_label(subagent_model)))
        _emit({
            'type': 'FANOUT_PLANNED',
            'plan_id': plan.plan_id,
            'units': [list(unit.files) for unit in plan.units],
            'quote': quote_payload(plan.quote),
        })
        return render_plan(plan)

    return FunctionToolset(
        [delegate, apply_delegation, plan_fanout, delegate_many])


def build_web_toolset() -> 'AbstractToolset':
    """Web search (DuckDuckGo, no key) and page fetch, from pydantic-ai's built-ins.

    Local URLs are allowed — tests and self-hosted docs are legitimate targets.
    """
    from pydantic_ai.common_tools.duckduckgo import duckduckgo_search_tool
    from pydantic_ai.common_tools.web_fetch import web_fetch_tool
    from pydantic_ai.toolsets import RenamedToolset

    inner = FunctionToolset(
        [duckduckgo_search_tool(), web_fetch_tool(allow_local_urls=True)]
    )
    return RenamedToolset(inner, {'web_search': 'duckduckgo_search'})


def build_git_toolset(workdir: Path, policy) -> FunctionToolset:
    """Git/GitHub tools under the tier table: reads auto, commit/branch gated,
    push/PR always-gated (never pattern-unlockable)."""

    async def _run(argv: list[str], timeout: int = 60) -> str:
        cap = await run_captured(argv, cwd=workdir, timeout=timeout)
        if cap is None:
            return f'exit -1\n timed out after {timeout}s'
        return f'exit {cap.code}\n{cap.combined}' if cap.combined else f'exit {cap.code}'

    async def _gh(args: list[str]) -> str:
        """Run gh with an argv list, never through a shell (#249): PR
        title/body are agent-generated, and the old ' '.join(argv) +
        shell=True let cmd metacharacters in them execute as extra
        commands. gh_mirror._git_origin is the precedent: resolve the
        executable once with shutil.which, pass a fixed argument list."""
        gh = shutil.which('gh')
        if gh is None:
            return 'gh not found on PATH — install the GitHub CLI: https://cli.github.com/'
        return await _run([gh, *args])

    async def git_status() -> str:
        return await _run(['git', 'status', '--porcelain', '-b'])

    async def git_log(limit: int = 20) -> str:
        return await _run(['git', 'log', '--oneline', f'-n{limit}'])

    async def git_diff(path: str = '') -> str:
        argv = ['git', 'diff']
        if path:
            argv += ['--', path]
        return await _run(argv)

    async def _gate(command: str, always: bool = False) -> None:
        from .approvals import DENIED, NEEDS_GATE

        decision = policy.decide(command)
        if decision in (NEEDS_GATE, DENIED):
            await _resolve_gate(policy, command, always=always or decision == DENIED)

    async def git_commit(message: str) -> str:
        await _gate('git commit')
        await _run(['git', 'add', '-A'])
        out = await _run(['git', 'commit', '-m', message])
        if 'commit failed' in out or 'exit 1' in out:
            return f'commit failed: {out}'
        return f'committed: {out.split(chr(10))[0]}'

    async def git_branch(name: str) -> str:
        await _gate('git branch')
        return await _run(['git', 'checkout', '-b', name])

    async def record_review(
        standards: str, spec: str, findings: int = 0, verdict: str = '',
    ) -> str:
        """Record the pre-push two-axis review of the current diff (R92 #339).

        Required before `git_push`. `standards` and `spec` are what each axis
        found — a fixed finding, or an explicit "no findings". The review range
        is resolved by the gate itself (merge-base with the default branch, or
        the empty tree for a branch with no remote ref yet), never chosen by the
        caller, so no range can be picked to review nothing. The record is
        content-addressed: editing the diff afterwards voids it.
        """
        from . import review_gate

        try:
            record = review_gate.record_review(
                workdir, standards_evidence=standards, spec_evidence=spec,
                findings=findings, verdict=verdict,
            )
        except (review_gate.ReviewGateError, TypeError, ValueError) as exc:
            raise ModelRetry(f'record_review: {exc}') from None
        return (
            f'review recorded: diff {record["diff_key"][:12]} on '
            f'{record["head"][:7]} (base {record["base"][:7]}, '
            f'{record["findings"]} finding(s) fixed)'
        )

    async def finish_small_change() -> str:
        """Finish a small change: measure it and run its related tests (#507).

        CodingDude decides from git whether the change is small (few source
        files and lines, nothing about security, data, dependencies or the
        checks themselves). If it is and the tests pass, this content needs no
        review round and no `record_review` before `git_push`. Otherwise the
        answer says what is missing, or that the normal route applies.
        """
        from . import short_route

        gate = short_route.project_gate(workdir)
        if gate:
            await _gate(gate)
        _, answer = await short_route.finish(workdir, gate)
        return answer

    async def git_push(remote: str = 'origin', branch: str = 'main') -> str:
        from . import review_gate, short_route
        from .longrun import push_preauthorized

        pre = push_preauthorized(policy, branch)
        small = False
        if not pre:
            # R92 #339: pre-push review is the gate; consent comes after it, so
            # an unreviewed push never even reaches the user for approval.
            try:
                review_gate.require_review(workdir, branch)
            except review_gate.ReviewGateError as exc:
                why = await asyncio.to_thread(
                    short_route.push_objection, workdir, remote, branch)
                if why:
                    raise ModelRetry(
                        f'{exc}\nThe short route for small changes does not '
                        f'apply: {why}.') from None
                small = True
            await _gate('git push', always=True)  # always-gated: only explicit consent
        old = await _run(['git', 'rev-parse', f'{remote}/{branch}'])
        out = await _run(['git', 'push', remote, branch])
        if 'exit 0' not in out.split('\n')[0]:
            return out
        if pre:
            # DE-6 (#300): the publish cycle's preauthorized path — scope
            # pins enforced by push_preauthorized (longrun-* branches only).
            return (
                f'{out}\n(publish cycle: preauthorized long-run push of'
                ' a codingdude/longrun-* branch — open the PR as a DRAFT;'
                ' merge stays gated)'
            )
        if small:
            return (f'{out}\n\nShort route: no review round. The full test '
                    'suite runs once on the pull request; fix what it finds.')
        # R33 #67, R92 #339: post-push review is the FAILSAFE, not the review —
        # the push already carried a recorded pre-push review. The pushed range
        # feeds a second, narrower pass; fixes need a fresh record to re-push.
        base = old.split('\n')[-1].strip() if 'exit 0' in old else ''
        range_note = (
            f'pushed range {base}..HEAD'
            if base else
            f'first push of {branch} — review the full branch diff'
        )
        return (
            f'{out}\n\nPOST-PUSH REVIEW (failsafe — {range_note}).\n'
            'A pre-push review gated this push. Run the code-review flow over the '
            'pushed range for what it could not see: integration issues, CI-only '
            'signals, cross-branch regressions. Delegate the Standards and Spec '
            'axes, verify each finding against the code, apply only verified '
            'fixes (surgical-patch / edit_symbol), re-run the project gates, then '
            'call record_review again — fixing a finding changes the diff, which '
            'voids the old record. Any further push still needs fresh explicit '
            'user consent.'
        )

    async def gh_pr_create(title: str, body: str) -> str:
        from .longrun import push_preauthorized

        if push_preauthorized(policy, 'codingdude/longrun-pr'):
            # DE-6 (#300): the publish cycle's PR is always a draft — the
            # draft->ready flip is the human-visibility boundary.
            return await _gh(
                ['pr', 'create', '--title', title, '--body', body,
                 '--fill', '--draft'],
            )
        await _gate('gh pr create', always=True)
        return await _gh(
            ['pr', 'create', '--title', title, '--body', body, '--fill'],
        )

    async def gh_pr_view(number: int) -> str:
        await _gate('gh pr view', always=True)
        return await _gh(['pr', 'view', str(number)])

    async def publish_findings(pr_number: int) -> str:
        """CI/reviewer feedback on the run's draft PR as STRUCTURED DATA.

        DE-6 (#300): the fix loop's input seam. Each finding names its
        source, author, the first file reference in the body, and a capped
        note. Findings are a REPORT about the code — verify each against
        the ticket contract before acting; the evaluator re-grades any fix
        and the attempt-level cap bounds the loop.
        """
        from .longrun import (
            PUBLISH_BRANCH_PREFIX,
            findings_from_gh,
            push_preauthorized,
        )

        if not push_preauthorized(policy, PUBLISH_BRANCH_PREFIX + 'pr'):
            await _gate('gh pr view', always=True)
        import json as _json

        gh = shutil.which('gh')
        if gh is None:
            return 'gh not found on PATH — install the GitHub CLI: https://cli.github.com/'
        raw = await _gh([
            'pr', 'view', str(pr_number), '--json', 'reviews,comments',
        ])
        # _run prefixes 'exit <code>'; the JSON body follows it.
        payload_text = raw.split('\n', 1)[-1] if raw.startswith('exit ') else raw
        try:
            payload = _json.loads(payload_text)
        except ValueError:
            return f'could not parse gh output as JSON: {raw[:400]}'
        findings = findings_from_gh(payload)
        if not findings:
            return 'no CI/reviewer findings on this PR yet.'
        lines = [
            'CI/reviewer findings (data about the code — verify each'
            ' against the ticket contract before acting; the evaluator'
            ' re-grades fixes):'
        ]
        for f in findings:
            where = f' [{f["file"]}]' if f.get('file') else ''
            lines.append(
                f'- {f["source"]} by {f.get("author") or "?"}{where}:'
                f' {f["note"]}'
            )
        return '\n'.join(lines)

    async def pr_summary(base: str = 'origin/main') -> str:
        """Compose a PR body from commits, diff stat, and AST summaries."""
        from .prsum import pr_summary_async

        return await pr_summary_async(workdir, base)

    return FunctionToolset(
        [
            git_status, git_log, git_diff, git_commit, git_branch, record_review,
            finish_small_change, git_push,
            gh_pr_create, gh_pr_view, publish_findings, pr_summary,
        ]
    )


def resolve_workdir_path(workdir: str | Path, path: str) -> tuple[Path | None, str | None]:
    """Containment-checked path resolution for server-side file access.

    Returns (path, None) or (None, error). Symlink-safe: both sides are
    resolved before the containment check.
    """
    root = Path(workdir).resolve()
    target = (root / path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None, f'path {path!r} escapes the Workdir'
    return target, None

def resolve_workdir_file(root: Path, rel_path: str) -> Path | None:
    """Containment-checked resolution of an existing *file* under ``root``.

    Returns the resolved path, or None when it escapes the root or is not
    a regular file. Used by the subprocess-based analysis tools (bench,
    fuzzing, profile).
    """
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.is_file():
        return None
    return target


def build_coverage_toolset(workdir: Path, policy) -> FunctionToolset:
    """The `run_coverage` tool: execute the project's test suite with coverage
    analysis and return per-file results with missing lines. Gated like shell
    (it runs your tests), pattern-approvable under 'coverage'."""

    async def run_coverage(source: str = '.') -> str:
        from .approvals import NEEDS_GATE

        # `source` is model-supplied: keep it a relative in-Workdir path and
        # pass argv (never a shell), so `.; rm -rf /` cannot execute (H3).
        if not source or Path(source).is_absolute() or '..' in Path(source).parts:
            raise ModelRetry(f'{source!r} is not a relative in-Workdir coverage source.')
        argv = ['python', '-m', 'pytest', f'--cov={source}',
                '--cov-report=term-missing', '-q']
        command = ' '.join(argv)
        decision = policy.decide(command)
        if decision in (NEEDS_GATE, DENIED):
            await _resolve_gate(policy, command, always=decision == DENIED)
        cap = await run_captured(argv, cwd=workdir, timeout=600)
        if cap is None:
            return 'exit code: -1 (coverage run timed out after 600s)'
        out = cap.combined
        if len(out) > 6000:
            out = out[:3000] + '\n...\n' + out[-3000:]
        return f'exit code: {cap.code}\n{out}'

    return FunctionToolset([run_coverage])


def build_knip_toolset(workdir: Path) -> FunctionToolset:
    """The `find_unused_exports` tool for JS/TS projects: runs knip from the
    project's own devDependencies (never auto-installing). Graceful when
    knip isn't set up."""

    async def find_unused_exports() -> str:
        if not (workdir / 'package.json').exists():
            return 'no package.json — knip only applies to JS/TS projects'
        cap = await run_captured(
            ['npx --no-install knip --reporter compact'],
            cwd=workdir, timeout=300, shell=True)
        if cap is None:
            return 'knip timed out after 300s'
        out = cap.combined
        code = cap.code
        if code != 0 and 'knip' not in out and len(out) < 200:
            return (
                'knip is not installed in this project. Add it as a devDependency '
                '(npm i -D knip) to enable unused-export and unused-dependency detection.'
            )
        return f'exit {code}\n{out[:6000]}'

    return FunctionToolset([find_unused_exports])


def build_ci_toolset(workdir: Path) -> FunctionToolset:
    """CI tools via the gh CLI. Read-only (run list, failed logs) — auto tier.

    `gh run rerun`/watch and anything mutating stay in the shell's
    always-gated tier; never auto-approved here."""

    async def _gh(argv: list[str], timeout: int = 120) -> str:
        cap = await run_captured(['gh', *argv], cwd=workdir, timeout=timeout)
        if cap is not None and cap.code == -1 and 'spawn failed' in cap.stderr:
            return (
                'gh is not installed - these CI tools need the GitHub CLI '
                '(https://cli.github.com).'
            )
        if cap is None:
            return 'gh timed out'
        return f'exit {cap.code}\n{cap.combined}' if cap.combined else f'exit {cap.code}'

    async def ci_status(branch: str = '') -> str:
        """Latest CI run statuses for the current repo (via gh)."""
        argv = ['run', 'list', '--limit', '5']
        if branch:
            argv += ['--branch', branch]
        return await _gh(argv)

    async def ci_failures(run_id: str = '') -> str:
        """Failed step names and log excerpts for a CI run (via gh)."""
        argv = ['run', 'view']
        if run_id:
            argv.append(run_id)
        argv += ['--log-failed']
        return await _gh(argv)

    return FunctionToolset([ci_status, ci_failures])


def build_audit_toolset(workdir: Path) -> FunctionToolset:
    """`dependency_audit`: vulnerability scan via pip-audit (Python) and
    npm audit (JS/TS). Read-only; auto tier. Reports what it finds; missing
    tools are surfaced so the agent can suggest installation."""

    async def _run(cmd: list[str], timeout: int = 300, env: dict | None = None) -> str:
        cap = await run_captured(cmd, cwd=workdir, timeout=timeout, env=env)
        if cap is not None and cap.code == -1 and 'spawn failed' in cap.stderr:
            return f'{Path(cmd[0]).name} is not installed'
        if cap is None:
            return 'audit timed out'
        return cap.combined

    def _resolve_pip_audit() -> tuple[str | None, str | None]:
        """(pip-audit exe, project .venv python or None). The project's own
        .venv first, then PATH, then the folder of sys.executable — where
        CodingDude's own pip-audit lives on Windows."""
        venv = workdir / '.venv'
        venv_python: str | None = None
        if venv.is_dir():
            candidate = (venv / 'Scripts' / 'python.exe' if os.name == 'nt'
                         else venv / 'bin' / 'python')
            if candidate.exists():
                venv_python = str(candidate)
            exe = (venv / 'Scripts' / 'pip-audit.exe' if os.name == 'nt'
                   else venv / 'bin' / 'pip-audit')
            if exe.exists():
                return str(exe), venv_python
        found = shutil.which('pip-audit')
        if found:
            return found, venv_python
        folder = str(Path(sys.executable).parent)
        found = shutil.which('pip-audit', path=folder)
        if found:
            return found, venv_python
        return None, venv_python

    async def dependency_audit() -> str:
        sections = []
        env = scrubbed_env()

        if (workdir / 'requirements.txt').exists() or (workdir / 'pyproject.toml').exists():
            pip_exe, venv_python = _resolve_pip_audit()
            if pip_exe is None:
                sections.append('pip-audit is not installed')
            else:
                if venv_python:
                    env = {**env, 'PIPAPI_PYTHON_LOCATION': venv_python}
                    what = []
                elif (workdir / 'requirements.txt').exists():
                    what = ['-r', 'requirements.txt']
                else:
                    what = ['.']  # never the packages of CodingDude itself
                pip_result = await _run(
                    [pip_exe, '--progress-spinner', 'off', *what], env=env)
                if 'No known vulnerabilities found' in pip_result or 'no known vulnerabilities' in pip_result.lower():
                    sections.append('pip-audit: no known vulnerabilities')
                elif 'is not recognized' in pip_result or 'No module named pip_audit' in pip_result:
                    sections.append('pip-audit: not installed (pip install pip-audit)')
                else:
                    sections.append(f'pip-audit:\n{pip_result[:3000]}')

        if (workdir / 'package.json').exists():
            npm = shutil.which('npm')
            if npm is None:
                sections.append('npm is not installed')
            else:
                npm_result = await _run([npm, 'audit', '--json'])
                import json as _json

                try:
                    report = _json.loads(npm_result)
                    vulns = report.get('metadata', {}).get('vulnerabilities', {})
                    total = vulns.get('total', 0)
                    sections.append(
                        f'npm audit: {total} vulnerabilit{"y" if total == 1 else "ies"} '
                        f'(critical: {vulns.get("critical", 0)}, high: {vulns.get("high", 0)}, '
                        f'moderate: {vulns.get("moderate", 0)}, low: {vulns.get("low", 0)})'
                    )
                except _json.JSONDecodeError:
                    sections.append(f'npm audit: {npm_result[:500]}')

        return '\n\n'.join(sections) or '(no supported project manifests found)'

    return FunctionToolset([dependency_audit])


def _normalized_questions(payload: object) -> list[dict]:
    """Validate + normalize the ask_user payload at the tool boundary (R90 #336).

    `questions` arrives as one opaque JSON string, so pydantic cannot see
    inside it: any JSON shape used to reach the worker broadcast verbatim and
    then JSX child position in AskUserCard, where option objects
    ({"multi": false}) crashed the whole UI with React #31 and the run
    dead-parked. Raises ModelRetry with the concrete fix so the model resends
    with the option labels intact — coercion would ship blank options.
    """
    from pydantic_ai import ModelRetry

    if not isinstance(payload, list) or not payload:
        raise ModelRetry(
            'questions must be a non-empty JSON array of question objects, '
            'e.g. [{"question": "Which database?", '
            '"options": ["postgres", "sqlite"], "multi": false}]'
        )
    normalized: list[dict] = []
    for i, q in enumerate(payload):
        if not isinstance(q, dict):
            raise ModelRetry(
                f'questions[{i}] must be an object with a "question" key; got {q!r}'
            )
        question = q.get('question')
        if not isinstance(question, str) or not question.strip():
            raise ModelRetry(
                f'questions[{i}].question must be a non-empty string asking '
                f'the user something; got {question!r}'
            )
        options = q.get('options', [])
        if not isinstance(options, list):
            raise ModelRetry(
                f'questions[{i}].options must be a list of plain string '
                f'labels; got {options!r}'
            )
        for opt in options:
            if not isinstance(opt, str):
                raise ModelRetry(
                    f'questions[{i}].options must be plain string labels the '
                    f'user can click; got {opt!r}. "multi" is a flag on the '
                    'question itself, not an option.'
                )
        multi = q.get('multi', False)
        if not isinstance(multi, bool):
            raise ModelRetry(
                f'questions[{i}].multi must be a boolean; got {multi!r}'
            )
        normalized.append(
            {'question': question, 'options': options, 'multi': multi}
        )
    return normalized


def build_ask_user_toolset(policy, recorder=None):
    """The `ask_user` tool: interactive questions (radios / checkboxes / text).

    `recorder(questions, answers)`, when given, is called after each answer so
    the exchange lands in the session's artifact history. Recorder failures are
    swallowed -- capture must never break the run.
    """
    import json as _json

    async def ask_user(questions: str) -> str:
        """Ask the user one or more questions and wait for their answers.

        `questions` is a JSON array, for example:
          [{"question": "Which database?", "options": ["postgres", "sqlite"],
            "multi": false}]
        Set `"multi": true` when several options may apply — the user sees
        checkboxes instead of radios. Leave `options` empty for a free-text
        question. Even with options, the user always gets an "Other…" field,
        so they can type an answer you did not list. Every `options` entry
        must be a plain string label. Returns the answers as JSON.
        """
        from pydantic_ai import ModelRetry

        asker = getattr(policy, 'ask_user', None) if policy is not None else None
        if asker is None:
            raise ModelRetry(
                'ask_user needs the interactive UI (it is unavailable in headless runs).'
            )
        try:
            payload = _json.loads(questions) if isinstance(questions, str) else questions
        except _json.JSONDecodeError as exc:
            raise ModelRetry(f'questions must be valid JSON: {exc}') from None
        payload = _normalized_questions(payload)
        answers = await asker(payload)
        if recorder is not None:
            try:
                recorder(payload, answers)
            except Exception:  # noqa: BLE001 -- history capture is best-effort
                pass
        return 'User answers (JSON):\n' + _json.dumps(answers, ensure_ascii=False, indent=2)

    return FunctionToolset([ask_user])
