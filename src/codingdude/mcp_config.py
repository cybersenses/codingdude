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
"""MCP server configuration: global config merged with per-project overrides.

Files use the Claude-Desktop `mcpServers` JSON shape plus a CodingDude
extension, `disabled`: a list of server names excluded from runs. The project
file (`<workdir>/.codingdude/mcp.json`) wins per server name over the global
one (`~/.codingdude/mcp.json`).
"""

import asyncio
import hashlib
import json
import shutil
import tempfile
from pathlib import Path

from pydantic_ai import mcp

from .project_key import project_root


def _load_config_file(path: Path) -> dict:
    if not path.exists():
        return {'mcpServers': {}, 'disabled': [], 'enabled': []}
    raw = json.loads(path.read_text(encoding='utf-8'))
    return {
        'mcpServers': raw.get('mcpServers', {}),
        'disabled': raw.get('disabled', []),
        'enabled': raw.get('enabled', []),
    }


def merged_mcp_config(home: Path, workdir: Path) -> dict:
    """Global config overlaid by the project config (project wins per name)."""
    merged = _load_config_file(home / 'mcp.json')
    project = _load_config_file(project_root(workdir) / '.codingdude' / 'mcp.json')
    merged['mcpServers'].update(project['mcpServers'])
    # Project `enabled` overrides a global `disabled` for that server (M8).
    merged['disabled'] = sorted(
        (set(merged['disabled']) | set(project['disabled'])) - set(project.get('enabled', []))
    )
    return merged


def _default_mcp_servers() -> dict:
    """Known default servers, resolved for this machine (absent binary -> absent entry).

    Windows can't CreateProcess a batch shim (.cmd/.bat) directly — go through cmd.
    """
    servers: dict = {}
    codegraph = shutil.which('codegraph')
    if codegraph:
        args = ['serve', '--mcp']
        command = codegraph
        if codegraph.lower().endswith(('.cmd', '.bat')):
            command, args = 'cmd', ['/c', codegraph, *args]
        servers['codegraph'] = {
            'type': 'stdio',
            'command': command,
            'args': args,
            # The granular graph tools are cheap for agents and complement
            # the single 'explore' tool the vendor enables by default.
            'env': {'CODEGRAPH_MCP_TOOLS': 'explore,search,callers,callees,impact'},
        }
    npx = shutil.which('npx')
    if npx:
        # Pinned versions (R76): `@latest` costs a registry round-trip on
        # every spawn and silently upgrades mid-project; a pin spawns from
        # the local npx cache immediately.
        command, npx_args = npx, ['-y', '@z_ai/mcp-server@0.1.6']
        cdt_command, cdt_args = npx, ['-y', 'chrome-devtools-mcp@1.12.0',
                                      '--no-usage-statistics', '--no-update-checks']
        if npx.lower().endswith(('.cmd', '.bat')):
            command, npx_args = 'cmd', ['/c', npx, *npx_args]
            cdt_command, cdt_args = 'cmd', ['/c', npx, *cdt_args]
        # The Z.AI vision server (GLM coding plan): key referenced via env
        # expansion, never stored in the file. A missing key fails the server
        # at connect; spawn/connect failures the pre-flight recognises drop
        # it for the run with a warning (same caveat as chrome-devtools:
        # toolset shapes it cannot verify are kept).
        servers['zai-vision'] = {
            'type': 'stdio',
            'command': command,
            'args': npx_args,
            'env': {'Z_AI_API_KEY': '${ZAI_API_KEY:-}', 'Z_AI_MODE': 'ZAI'},
        }
        # Chrome DevTools for agents (R61): browser automation, console,
        # network, and performance traces for automated testing. Google's
        # usage statistics and update checks are on by default; both are
        # disabled here. Spawn/connect failures the pre-flight recognises
        # drop the server for the run with a warning; toolset shapes it
        # cannot verify are kept unverified (mcp_config `_find_list_tools`).
        servers['chrome-devtools'] = {
            'type': 'stdio',
            'command': cdt_command,
            'args': cdt_args,
        }
    return servers


def ensure_default_mcp(home: Path) -> None:
    """Additively seed the global mcp.json with default servers.

    A missing file is created with all available defaults. An existing file
    gets any *missing* known-default server added; existing entries are never
    modified or removed (user edits win).
    """
    path = home / 'mcp.json'
    servers = _default_mcp_servers()
    if not servers:
        return
    if path.exists():
        config = _load_config_file(path)
        new_servers = {name: conf for name, conf in servers.items() if name not in config['mcpServers']}
        if not new_servers:
            return
        config['mcpServers'].update(new_servers)
    else:
        config = {'mcpServers': servers, 'disabled': []}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2), encoding='utf-8')


def list_mcp_servers(home: Path, workdir: Path) -> list[dict]:
    """List MCP servers configured for this project."""
    config = merged_mcp_config(home, workdir)
    disabled = set(config['disabled'])
    return [
        {'name': name, 'config': conf, 'disabled': name in disabled}
        for name, conf in config['mcpServers'].items()
    ]


def set_mcp_disabled(home: Path, workdir: Path, name: str, disabled: bool) -> bool:
    """Toggle a server in the project config (creating it if needed).
    Returns False if the server name doesn't exist."""
    config = merged_mcp_config(home, workdir)
    if name not in config['mcpServers']:
        return False

    project_path = workdir / '.codingdude' / 'mcp.json'
    project = _load_config_file(project_path)
    disabled_set = set(project['disabled'])
    enabled_set = set(project.get('enabled', []))
    if disabled:
        disabled_set.add(name)
        enabled_set.discard(name)
    else:
        # Project-level enable overrides a global disable (self-review M8).
        disabled_set.discard(name)
        enabled_set.add(name)
    project['disabled'] = sorted(disabled_set)
    project['enabled'] = sorted(enabled_set)
    project_path.parent.mkdir(parents=True, exist_ok=True)
    project_path.write_text(json.dumps(project, indent=2), encoding='utf-8')
    return True


def _with_project_cwd(conf: dict, workdir: Path) -> dict:
    """#459: bind a spawned stdio server's process to the project it serves.

    A child spawned with no `cwd` inherits CodingDude's own working directory —
    the install checkout — and pydantic-ai's config loader passes no MCP
    `roots` (`MCPToolset(transport, id=name)`, mcp.py:2416). A server that
    resolves its project from cwd therefore answered every project with the
    harness's graph; codegraph does exactly that, which is why navigation
    landed in CodingDude whatever workdir was open (measured: no cwd + no `-p`
    resolved `boot_codegraph` to src/codingdude/codegraph_boot.py:133 while the
    fixtures beside it were invisible).

    An authored `cwd` wins — the user's config is not second-guessed — and a
    `url` entry spawns no process, so there is nothing to bind. The path is
    resolved here rather than trusting callers: a relative workdir would
    otherwise resolve against the server's own directory, which is the exact
    defect this binding exists to remove.
    """
    if 'command' not in conf or conf.get('cwd'):
        return conf
    return {**conf, 'cwd': str(Path(workdir).resolve())}


def load_merged_mcp_toolsets(home: Path, workdir: Path) -> list:
    """Toolsets for every enabled MCP server; empty list when none configured.

    The merged config is written to a temp file for pydantic-ai's loader,
    which speaks the same mcpServers JSON shape. Spawn happens lazily at
    agent enter time, so a broken server would otherwise kill the run
    mid-flight — see `verify_mcp_toolsets`.

    Each stdio entry is bound to `workdir` first (`_with_project_cwd`). The
    binding happens here, not in `merged_mcp_config`, so the settings surface
    keeps showing what the user authored; it is also why the temp file's digest
    is per-workdir — two projects with identical config must not share one
    temp file, or the second would inherit the first's cwd.
    """
    config = merged_mcp_config(home, workdir)
    enabled_servers = {
        name: _with_project_cwd(conf, workdir)
        for name, conf in config['mcpServers'].items()
        if name not in config['disabled']
    }
    if not enabled_servers:
        return []
    merged = {'mcpServers': enabled_servers}
    digest = hashlib.sha256(json.dumps(merged, sort_keys=True).encode()).hexdigest()[:16]
    tmp = Path(tempfile.gettempdir()) / f'codingdude-mcp-{digest}.json'
    tmp.write_text(json.dumps(merged), encoding='utf-8')
    return mcp.load_mcp_toolsets(tmp)


def _find_list_tools(obj, depth: int = 0):
    """The inner toolset that speaks `list_tools` (PrefixedToolset wraps it)."""
    if hasattr(obj, 'list_tools'):
        return obj
    if depth > 6:
        return None
    for value in getattr(obj, '__dict__', {}).values():
        found = _find_list_tools(value, depth + 1)
        if found is not None:
            return found
    return None


async def verify_mcp_toolsets(
    names: list[str], toolsets: list, attempts: int = 2,
) -> tuple[list, list[dict]]:
    """Pre-flight every MCP server, in parallel: connect, list tools, retry once.

    A server that can't initialize is dropped for this run with a warning
    instead of raising mid-run — before this, one flaky codegraph spawn
    killed the whole run before the agent could do anything about it.
    Servers verify concurrently: spawn + handshake is the startup tax for
    every npx-backed server, and serially it multiplies.

    A healthy server's session is left ENTERED (pydantic-ai's toolset enter
    is refcounted), so the agent's own enter reuses the live connection —
    no second initialize handshake — and the pre-listed tools stay cached
    for the run. The session closes when the worker exits (stdio EOF ends
    the child process).

    Returns (healthy_toolsets, report) where report is a per-server
    [{name, ok, error}] list — the raw material for the MCP_STATUS trace
    event and the agent's `## MCP Status` instructions block, so a
    mandated-but-dead server is visible to the agent, not just server logs.
    """
    import logging

    async def verify_one(name: str, toolset) -> tuple[bool, str | None]:
        inner = _find_list_tools(toolset)
        if inner is None:
            return True, None  # nothing to verify; keep it
        last_exc: Exception | None = None
        for _attempt in range(max(1, attempts)):
            try:
                await inner.__aenter__()
                try:
                    await inner.list_tools()
                except Exception:
                    # Unwind this attempt's session before retrying or
                    # abandoning — a failed list must not leak the refcount.
                    await inner.__aexit__(None, None, None)
                    raise
                return True, None
            except Exception as exc:  # noqa: BLE001 — spawn failures are expected flakiness
                last_exc = exc
        logging.getLogger(__name__).warning(
            'MCP server %s failed to initialize (%s); disabled for this run',
            name, last_exc,
        )
        return False, str(last_exc)

    results = await asyncio.gather(
        *(verify_one(name, toolset)
          for name, toolset in zip(names, toolsets, strict=True))
    )
    healthy: list = []
    report: list[dict] = []
    for name, toolset, (ok, error) in zip(names, toolsets, results, strict=True):
        report.append({'name': name, 'ok': ok, 'error': error})
        if ok:
            healthy.append(toolset)
    return healthy, report


def merged_mcp_server_names(home: Path, workdir: Path) -> list[str]:
    """Enabled server names in the same order load_merged_mcp_toolsets yields."""
    config = merged_mcp_config(home, workdir)
    return [
        name for name in config['mcpServers']
        if name not in config['disabled']
    ]
