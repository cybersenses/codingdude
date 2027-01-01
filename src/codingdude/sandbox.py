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
"""R5 sandboxed prototype environments — tier 1: git worktree + ephemeral venv.

Every tool result states its tier (`tier=worktree+venv`) and whether Docker
was detected, so thickening to tier 2 (containers) is never a silent degrade.
Promotion into the real workdir is gated through the normal approval flow —
never a bypass (see docs/specs/R5-tracer-sandbox.md).
"""

import logging
import os
import shutil
import socket
import subprocess
from pathlib import Path

from pydantic_ai.toolsets import FunctionToolset

from .tools import _resolve_gate, run_captured, scrubbed_env, shell_argv
from .worktrees import (
    BRANCH_PREFIX,
    WORKTREE_DIRNAME,
    WorktreeError,
    create_worktree,
    remove_worktree,
)

logger = logging.getLogger(__name__)

EXEC_TIMEOUT = 300


def _git(workdir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(['git', *args], cwd=workdir, capture_output=True,
                          text=True, env=scrubbed_env())


def docker_cli() -> str | None:
    """Resolve a usable docker CLI ('docker', or 'docker.exe' from WSL)."""
    for name in ('docker', 'docker.exe'):
        path = shutil.which(name)
        if path is not None:
            return path
    return None


DOCKER_PROBE_TIMEOUT = 30
# A pull is a network operation over image layers, not a local query, so it
# gets its own bounded budget. Unbounded was the defect (#368): a wedged
# daemon hung the caller forever, and for the import-time probe that meant the
# CI job sat silent until its 30-minute cap.
IMAGE_PULL_TIMEOUT = 180


def _docker_probe(
    cli: str, *args: str, timeout: int = DOCKER_PROBE_TIMEOUT,
) -> subprocess.CompletedProcess[str] | None:
    """Run one bounded docker call; None when the daemon does not answer.

    #368: an unhealthy or hung daemon must not escape as an exception. Most
    callers ask a yes/no question ("is docker usable?", "is the image here?",
    "is the container up?"), so an unanswerable probe is a NO. The removers
    ask no question, so there silence means no-op, not a hidden failure — they
    discard the result either way. `tests/test_sandbox.py` probed at import
    time, a 30s `docker info` timeout escaped as TimeoutExpired, and
    collection of the entire suite aborted — one slow daemon reddened the job.
    """
    try:
        return subprocess.run(  # nosec B603 - fixed-argv docker CLI, no shell
            [cli, *args], capture_output=True, text=True,
            env=scrubbed_env(), timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def docker_usable() -> bool:
    """CLI present AND daemon answering AND able to run LINUX containers —
    a broken daemon, or a Windows-containers daemon (windows-latest CI)
    that cannot run our linux images, must not be chosen.

    Never raises (#368): every probe is bounded and silence reports False,
    which is the path all four callers already handle."""
    cli = docker_cli()
    if cli is None:
        return False
    version = _docker_probe(cli, 'version', '--format', '{{.Server.Version}}')
    if version is None or version.returncode != 0:
        return False
    os_type = _docker_probe(cli, 'info', '--format', '{{.OSType}}')
    return os_type is not None and os_type.stdout.strip() == 'linux'


def container_image_ready(image: str) -> bool:
    """True when the image is available locally or can be pulled.

    Bounded and exception-free like `docker_usable()` (#368). An unanswerable
    inspect returns False rather than falling through to a pull: the pull
    would block against the same dead daemon for another full timeout."""
    if not docker_usable():
        return False
    cli = docker_cli()
    if cli is None:
        return False  # raced: the CLI vanished between the two probes
    inspect = _docker_probe(cli, 'image', 'inspect', image)
    if inspect is None:
        return False
    if inspect.returncode == 0:
        return True
    pull = _docker_probe(cli, 'pull', image, timeout=IMAGE_PULL_TIMEOUT)
    return pull is not None and pull.returncode == 0


def _docker_remove(container: str) -> None:
    """Best-effort `docker rm -f`, bounded like the probes above (#368).

    Fire-and-forget already — an absent container is fine — so an unanswerable
    daemon means "not confirmed", not a teardown that hangs. `lane.py`'s
    long-run cleanup reaches this, so before the bound it could wedge a worker
    on the same dead daemon it was trying to clean up after."""
    _docker_probe(docker_cli() or 'docker', 'rm', '-f', container)


def free_port() -> int:
    """A free localhost port for the sandbox preview (no tunnels in v1)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _make_venv(sandbox: Path) -> tuple[bool, str]:
    """Create `<sandbox>/.venv` — uv when available (fast), else stdlib venv.
    Returns (ok, detail)."""
    uv = shutil.which('uv')
    if uv is not None:
        proc = subprocess.run([uv, 'venv', str(sandbox / '.venv')],
                              capture_output=True, text=True, env=scrubbed_env())
        if proc.returncode == 0:
            return True, 'uv venv'
        detail = proc.stderr.strip() or proc.stdout.strip()
    else:
        detail = ''
    proc = subprocess.run(
        ['python', '-m', 'venv', str(sandbox / '.venv')],
        capture_output=True, text=True, env=scrubbed_env())
    if proc.returncode == 0:
        return True, 'python -m venv'
    detail = proc.stderr.strip() or proc.stdout.strip() or detail
    return False, detail


def _drive(path: Path) -> int:
    """The drive `path` is on, or would be: a store may not exist yet."""
    path = path.absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    return path.stat().st_dev


def _uv_store(uv: str) -> Path | None:
    """Where uv keeps its packages, by its own account."""
    proc = subprocess.run([uv, 'cache', 'dir'], capture_output=True, text=True,
                          env=scrubbed_env(), timeout=30)
    where = proc.stdout.strip()
    return Path(where) if proc.returncode == 0 and where else None


def package_store(sandbox: Path, uv: str) -> Path | None:
    """A store on the project's drive when uv's own is on another, else None.

    uv links files from a store on the same drive and has to copy them from any
    other. It sits in the git directory: never committed, never read as project
    source, gone with the project. Only subagents use it.
    """
    store = _uv_store(uv)
    if store is None or _drive(store) == _drive(sandbox):
        return None
    common = _git(sandbox, 'rev-parse', '--git-common-dir')
    if common.returncode:
        return None
    return (sandbox / common.stdout.strip()).resolve() / 'codingdude-uv'


def prepare_child_env(sandbox: Path) -> None:
    """A coding subagent's environment: `.venv` plus what the project locks.

    The project's gate may be `uv run --no-sync ...`, which installs nothing,
    so in an empty environment each child spent its requests on installing the
    test tools by hand. Best effort: without it a child still runs commands.
    """
    _make_venv(sandbox)
    uv = shutil.which('uv')
    if uv is None or not (sandbox / 'uv.lock').exists():
        return
    env = scrubbed_env()
    try:
        store = package_store(sandbox, uv)
        if store is not None:
            env['UV_CACHE_DIR'] = str(store)
        proc = subprocess.run([uv, 'sync', '--frozen'], cwd=sandbox,
                              capture_output=True, text=True,
                              env=env, timeout=EXEC_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning('subagent environment not installed: %s', exc)
        return
    if proc.returncode:
        logger.warning('subagent environment not installed: %s',
                       proc.stderr.strip()[-500:])


def _venv_bin(sandbox: Path) -> Path:
    venv_bin = sandbox / '.venv' / (
        'Scripts' if (sandbox / '.venv' / 'Scripts').exists() else 'bin')
    return venv_bin


def _status(workdir: Path) -> str:
    """git status excluding the sandboxes' own dir — teardown may legitimately
    remove it (git drops the untracked-dir entry once it is empty)."""
    lines = _git(workdir, 'status', '--porcelain').stdout.splitlines()
    return '\n'.join(line for line in lines if not line.endswith(WORKTREE_DIRNAME + '/'))


def _tier_line(tier: str = 'worktree+venv', image: str | None = None) -> str:
    if tier == 'container':
        return f'tier=container image={image} docker=available'
    return (f'tier=worktree+venv docker='
            f'{"available" if docker_usable() else "absent"}')


CONTAINER_IMAGE = 'python:3.12-alpine'
CONTAINER_PREFIX = 'codingdude-sb-'
CONTAINER_MOUNT = '/workspace'


async def _run(argv: list[str], cwd: Path, timeout: int) -> str:
    cap = await run_captured(argv, cwd=cwd, timeout=timeout)
    if cap is None:
        return f'exit -1\n command timed out after {timeout}s'
    return f'exit {cap.code}\n{cap.combined}' if cap.combined else f'exit {cap.code}'


async def container_running(container: str) -> bool:
    """True when the sandbox container is up and reachable.

    A read-only boolean query, so it takes the same bounded path as the probes
    above (#368). Unbounded it was the worst of the family: no timeout at all,
    so `sandbox_exec` against a wedged daemon did not fail — it hung."""
    proc = _docker_probe(
        docker_cli() or 'docker', 'inspect', '-f',
        '{{.State.Running}}', container)
    return proc is not None and proc.returncode == 0 and 'true' in proc.stdout


async def exec_in_sandbox_dir(
    workdir: Path, name: str, command: str, policy=None,
) -> str:
    """Run a command inside sandbox `name` (R17 shared core: the sandbox_exec
    tool and write-capable delegations use this one implementation)."""
    sandbox = workdir / WORKTREE_DIRNAME / name
    if not sandbox.exists():
        return f'error: no sandbox named {name} - create it first'
    from .approvals import DENIED, NEEDS_GATE
    from .tools import _resolve_gate

    if policy is not None:
        decision = policy.decide(command)
        if decision in (NEEDS_GATE, DENIED):
            await _resolve_gate(policy, command, always=decision == DENIED)
    container = CONTAINER_PREFIX + name
    if await container_running(container):
        summary = await _run([
            docker_cli() or 'docker', 'exec', '-w', CONTAINER_MOUNT,
            container, 'sh', '-c', command], sandbox, EXEC_TIMEOUT)
        return f'{summary} {_tier_line("container", CONTAINER_IMAGE)}'
    env_bin = _venv_bin(sandbox)
    env = scrubbed_env()
    path_key = next((k for k in env if k.lower() == 'path'), 'PATH')
    env[path_key] = f'{env_bin}{os.pathsep}{env.get(path_key, "")}'
    # The main agent's shell, not cmd.exe: that stops at the first newline and
    # still exits 0, so a script of several lines did nothing and said it had.
    cap = await run_captured(shell_argv(command), cwd=sandbox,
                             timeout=EXEC_TIMEOUT, env=env)
    if cap is None:
        return (f'exit -1\n command timed out after {EXEC_TIMEOUT}s and was '
                'stopped. It gets no longer when run again: run something '
                'smaller, such as only the tests for the files you changed.')
    summary = f'exit {cap.code}\n{cap.combined}' if cap.combined else f'exit {cap.code}'
    return f'{summary} {_tier_line()}'


async def create_sandbox(
    workdir: Path, name: str, tier: str = '', reuse_worktree: bool = False,
) -> str:
    """Create sandbox `name` (worktree + optional container/venv).

    The shared creation core: build_sandbox_toolset's `sandbox_create` tool
    and the long-run lane (#297) both call this one implementation, so the
    #292 container contracts (loopback-only publish, no host env, worktree
    mount only) hold for every creator.

    reuse_worktree (#305): when the worktree already exists (the worker's
    auto-resume re-creates the same lane name after attempt 1's timeout —
    its worktree is attempt 1's work product and must be reused, not
    refused), adopt it instead of failing with 'worktree already exists'.
    Interactive callers keep the default (False): a name collision there is
    a user mistake worth reporting, not something to adopt silently.
    """
    if tier not in ('', 'worktree', 'container'):
        return (f"error: unknown tier {tier!r} — use 'worktree' or "
                "'container'")
    want_container = tier == 'container' or (
        tier == '' and docker_usable())
    if want_container and not docker_usable():
        if tier == 'container':
            return ('error: docker requested but not available — no '
                    'sandbox created')
        want_container = False  # default tier: fall back, report it
    try:
        if reuse_worktree and (workdir / WORKTREE_DIRNAME / name).exists():
            sandbox = workdir / WORKTREE_DIRNAME / name
        else:
            sandbox = create_worktree(workdir, name)
    except WorktreeError as exc:
        return f'error: {exc}'
    if want_container:
        container = CONTAINER_PREFIX + name
        # Deterministic names: a stale container must not block reuse.
        _docker_remove(container)
        port = free_port()
        run = await _run([
            docker_cli() or 'docker', 'run', '-d', '--name', container,
            '-v', f'{sandbox}:{CONTAINER_MOUNT}', '-w', CONTAINER_MOUNT,
            '-p', f'127.0.0.1:{port}:8000', CONTAINER_IMAGE, 'sleep', 'infinity'],
            workdir, 120)
        if not run.startswith('exit 0'):
            _git(workdir, 'worktree', 'remove', '--force', str(sandbox))
            _git(workdir, 'worktree', 'prune')
            return f'error: container start failed: {run}'
        return (f'sandbox ready: {sandbox} (branch {BRANCH_PREFIX}{name}, '
                f'container {container}) preview=http://localhost:{port} '
                f'{_tier_line("container", CONTAINER_IMAGE)}')
    ok, detail = _make_venv(sandbox)
    if not ok:
        # Fail fast: a sandbox without a venv is not a sandbox; remove the
        # half-built worktree (branch included) so the name stays reusable.
        remove_worktree(workdir, name)
        return f'error: venv creation failed: {detail}'
    port = free_port()
    return (f'sandbox ready: {sandbox} (branch {BRANCH_PREFIX}{name}) '
            f'preview=http://localhost:{port} venv={detail} {_tier_line()}')


def remove_container(name: str) -> None:
    """Best-effort removal of sandbox `name`'s container (absent is fine)."""
    _docker_remove(CONTAINER_PREFIX + name)


def _iter_toolsets(toolsets):
    if isinstance(toolsets, (list, tuple)):
        for item in toolsets:
            yield from _iter_toolsets(item)
        return
    yield toolsets
    wrapped = getattr(toolsets, 'wrapped', None)
    if wrapped is not None:
        yield from _iter_toolsets(wrapped)
    inner = getattr(toolsets, 'toolsets', None)
    if inner is not None:
        yield from _iter_toolsets(inner)


def _copy_inspection(sandbox: Path, base: str) -> tuple[bool, str]:
    """(safe, reason) — safe=True means the copy may be removed.

    Uninspectable copies are kept too."""
    if not sandbox.exists():
        return False, 'uninspectable'
    status = _git(sandbox, 'status', '--porcelain')
    if status.returncode != 0:
        return False, 'uninspectable'
    if status.stdout.strip():
        return False, 'uncommitted work'
    if not base:
        return False, 'uninspectable'
    log = _git(sandbox, 'log', f'{base}..HEAD', '--oneline')
    if log.returncode != 0:
        return False, 'uninspectable'
    lines = log.stdout.strip().splitlines()
    if lines:
        return False, f'{len(lines)} commit(s)'
    return True, ''


def cleanup_created_sandboxes(toolsets, workdir: Path) -> list[str]:
    """Remove the sandbox copies the agent created during this task (#506).

    Runs on the run's exit path (success, failure or abort): a copy the agent
    made for a task is not left behind, and `git worktree list` stops naming
    it. Explicit `sandbox_create` names are tracked on the toolset's metadata
    by `build_sandbox_toolset`; lane worktrees are created directly and are
    the run's work product, not an agent copy.

    A copy is kept (and named in the report) when it cannot be inspected,
    when its worktree has uncommitted changes, or when it has commits since
    the commit it was created from (`copied_from` in the toolset metadata) —
    never compared with `main`, so a copy cut from a feature branch is still
    removed when it holds no work of its own (#506).
    """
    removed: list[str] = []
    seen: set[str] = set()
    for toolset in _iter_toolsets(toolsets):
        meta = getattr(toolset, 'metadata', None)
        if not isinstance(meta, dict):
            continue
        created = meta.get('created_copies')
        if not isinstance(created, list):
            continue
        copied_from = meta.get('copied_from')
        if not isinstance(copied_from, dict):
            copied_from = {}
        for name in list(created):
            if name in seen:
                continue
            seen.add(name)
            sandbox = workdir / WORKTREE_DIRNAME / name
            safe, reason = _copy_inspection(sandbox, copied_from.get(name, ''))
            if safe:
                remove_container(name)
                remove_worktree(workdir, name)
                removed.append(f'{name}, removed')
            else:
                removed.append(f'{name}, kept: {reason}')
        created.clear()
    return removed


def build_sandbox_toolset(workdir: Path, policy) -> FunctionToolset:
    """sandbox_create / sandbox_exec / sandbox_teardown / sandbox_promote:
    the tier-1 prototype lifecycle on top of git worktrees."""

    created: list[str] = []
    copied_from: dict[str, str] = {}

    def sandbox_path(name: str) -> Path:
        return workdir / WORKTREE_DIRNAME / name

    async def _container_running(container: str) -> bool:
        return await container_running(container)

    async def sandbox_create(name: str, tier: str = '') -> str:
        result = await create_sandbox(workdir, name, tier)
        if result.startswith('sandbox ready') and name not in created:
            created.append(name)
            base = _git(sandbox_path(name), 'rev-parse', 'HEAD')
            copied_from[name] = base.stdout.strip() if base.returncode == 0 else ''
        return result

    async def sandbox_exec(name: str, command: str) -> str:
        return await exec_in_sandbox_dir(workdir, name, command, policy)

    async def sandbox_teardown(name: str) -> str:
        sandbox = sandbox_path(name)
        if not sandbox.exists():
            return f'error: no sandbox named {name} — nothing to tear down'
        before = _status(workdir)
        # Container tier: remove the container first (ignore absent).
        _docker_remove(CONTAINER_PREFIX + name)
        _git(workdir, 'worktree', 'remove', '--force', str(sandbox))
        _git(workdir, 'worktree', 'prune')
        _git(workdir, 'branch', '-D', f'{BRANCH_PREFIX}{name}')
        if name in created:
            created.remove(name)
        after = _status(workdir)
        clean = 'workdir clean' if after == before else 'workdir CHANGED'
        return f'sandbox {name} torn down; {clean} {_tier_line()}'

    async def sandbox_promote(name: str, message: str) -> str:
        """Merge the sandbox branch into the main checkout — always gated:
        promotion touches the real workdir, so it needs explicit consent."""
        sandbox = sandbox_path(name)
        if not sandbox.exists():
            return f'error: no sandbox named {name} — nothing to promote'
        # Always gated: promotion touches the real workdir — explicit consent,
        # never pattern-unlockable (mirrors git push). yolo bypasses the gate
        # (ADR-0003 full-off switch), nothing else does.
        from .approvals import DENIED, NEEDS_GATE

        decision = policy.decide('git merge')
        if decision in (NEEDS_GATE, DENIED):
            await _resolve_gate(policy, 'git merge', always=decision == DENIED)
        merge = await _run(
            ['git', 'merge', f'{BRANCH_PREFIX}{name}', '--no-edit'], workdir, 120)
        if not merge.startswith('exit 0'):
            return f'error: merge failed: {merge}'
        teardown = await sandbox_teardown(name)
        return f'promoted {name}: {message}; {teardown}'

    return FunctionToolset(
        [sandbox_create, sandbox_exec, sandbox_teardown, sandbox_promote],
        metadata={'created_copies': created, 'copied_from': copied_from},
    )

