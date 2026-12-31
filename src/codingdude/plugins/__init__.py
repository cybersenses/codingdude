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
#
"""CodingDude plugin system.

Phase 1: a composition function that builds every toolset from a PluginContext.
Phase 2 (later): each builder becomes a Plugin class with tools(), hooks(),
and instructions(). The PluginContext and build_all() interface stay the same.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic_ai.models import Model
from pydantic_ai.toolsets import AbstractToolset

from codingdude.approvals import ApprovalPolicy
from codingdude.archlint import ArchLint, build_archlint_toolset
from codingdude.artifacts import ArtifactStore, build_artifacts_toolset
from codingdude.ast_tools import build_ast_toolset
from codingdude.check_code import build_check_toolset
from codingdude.config import Config, ThinkingSetting
from codingdude.db import Database
from codingdude.deadcode import build_deadcode_toolset
from codingdude.execution import ExecutionStore, build_execution_toolset
from codingdude.floorplan import build_floorplan_toolset
from codingdude.mcp_config import (
    load_merged_mcp_toolsets,
    merged_mcp_server_names,
    verify_mcp_toolsets,
)
from codingdude.memory import MemoryStore, build_memory_toolset
from codingdude.memory_archive import MemoryArchiveStore, build_archive_toolset
from codingdude.planning import build_planning_toolset
from codingdude.refactor import build_refactor_toolset
from codingdude.references import build_references_toolset
from codingdude.repo_map import build_repo_map_toolset
from codingdude.reveal import build_reveal_toolset
from codingdude.roadmap import RoadmapStore, build_roadmap_toolset
from codingdude.sandbox import build_sandbox_toolset
from codingdude.semantic import SemanticIndex, build_semantic_toolset
from codingdude.skills import SkillRegistry, build_skills_toolset
from codingdude.tools import (
    build_ask_user_toolset,
    build_audit_toolset,
    build_ci_toolset,
    build_coverage_toolset,
    build_delegation_toolset,
    build_git_toolset,
    build_knip_toolset,
    build_shell_toolset,
    build_toolset,
    build_web_toolset,
)
from codingdude.vision import build_vision_toolset
from codingdude.worktrees import build_worktree_toolset


@dataclass
class PluginContext:
    """Everything a plugin can access about the host."""

    workdir: Path
    config: Config
    db: Database
    session_id: str
    home: Path
    shell_bin: str = "bash"
    test_command: str = "pytest -q"
    fix_loop: bool = False
    approvals: ApprovalPolicy | None = None
    subagent_model: Model | None = None
    thinking: ThinkingSetting | None = None
    review_model: Model | None = None
    vision_model: Model | None = None
    embedder: object | None = None
    on_edit: Callable | None = None
    capture: Callable | None = None
    emitter: Callable | None = None
    # #297 DE-3: the long-run sandbox lane (None for interactive runs).
    lane: object | None = None
    # R93-A: per-run delegated-spend ledger, so the run's own usage row is
    # charged the remainder (see delegation.DelegatedSpend). None = unwired.
    spend_ledger: object | None = None
    # R111 DE-9 (#486): the run a delegation outcome belongs to.
    run_id: str | None = None
    # R111 DE-3 (REQ-12): how many delegation hops deep this assembly is.
    # 0 for a main-agent run; `delegate` refuses at MAX_DEPTH rather than
    # relying on the delegation toolset never being handed to a child.
    delegation_depth: int = 0
    # #296 DE-2: the resolved main run model — the evaluator's fallback slot
    # (chain: subagent → main; the registry re-points in #299).
    main_model: Model | None = None
    # A function profile's model by name, with the configured backup behind it.
    model_resolver: Callable[[str], Model] | None = None
    # Per-server MCP pre-flight results, populated by build_all: the raw
    # material for the engine's `## MCP Status` instructions block.
    mcp_health: list[dict] = field(default_factory=list)


def mcp_status_block(health: list[dict]) -> str:
    """Instructions block naming MCP servers that are down this run.

    Empty when everything is healthy — the agent only hears about MCP when
    a mandated capability is degraded, so it can adapt instead of silently
    no-op-ing directives like 'always use codegraph'.
    """
    dead = [r for r in health if not r.get('ok')]
    if not dead:
        return ''
    lines = [
        '## MCP Status',
        'These configured MCP servers are unavailable this run'
        ' (initialization failed); do not rely on their tools:',
    ]
    lines.extend(
        f"- {r['name']}: {r.get('error') or 'failed to initialize'}"
        for r in dead
    )
    return '\n'.join(lines)


async def build_all(ctx: PluginContext) -> list[AbstractToolset]:
    """Build every toolset for the current run."""
    toolsets: list[AbstractToolset] = [
        build_toolset(
            ctx.workdir,
            on_edit=ctx.on_edit,
            approvals=ctx.approvals,
            capture=ctx.capture,
        ),
    ]

    def on_render(rel_path: str) -> None:
        if ctx.emitter is not None:
            ctx.emitter({'type': 'RENDER_CAPTURED', 'path': rel_path})

    if ctx.approvals is not None:
        from codingdude.processes import ProcessRegistry

        process_registry = ProcessRegistry(
            on_event=ctx.emitter, db=ctx.db, session_id=ctx.session_id,
        )
        toolsets.extend([
            build_shell_toolset(
                ctx.workdir, ctx.approvals, shell_bin=ctx.shell_bin,
                on_render=on_render, registry=process_registry,
                lane=getattr(ctx, 'lane', None),
            ),
            build_git_toolset(ctx.workdir, ctx.approvals),
            build_coverage_toolset(ctx.workdir, ctx.approvals),
            build_sandbox_toolset(ctx.workdir, ctx.approvals),
            build_ask_user_toolset(
                ctx.approvals,
                recorder=lambda qs, ans: ArtifactStore(ctx.db, ctx.session_id).record_qa(qs, ans),
            ),
        ])

    # #296 DE-2: the evaluator pass — a read-only fresh-session grader.
    # DE-7a (#298): the evaluator staffs from its registry profile
    # ([models.functions.evaluator]) when configured; otherwise the
    # subagent→main chain (None when neither slot resolves, and every
    # trigger then skips with an honest note instead of grading).
    from codingdude.evaluator import (
        WorkEvaluator,
        resolve_evaluator_from_config,
        resolve_evaluator_model,
    )

    profile_model, profile_thinking = resolve_evaluator_from_config(
        ctx.config, ctx.model_resolver)
    evaluator_model = profile_model or resolve_evaluator_model(
        ctx.subagent_model, getattr(ctx, 'main_model', None))
    evaluator_thinking = (
        profile_thinking if profile_model is not None else ctx.thinking)
    evaluator = (
        WorkEvaluator(
            db=ctx.db, workdir=ctx.workdir, model=evaluator_model,
            thinking=evaluator_thinking,
            delegation_config=ctx.config.delegation,
            db_session=ctx.session_id,
            models=ctx.config.models,
        )
        if evaluator_model is not None else None
    )

    thinking_setting = ctx.thinking
    if ctx.subagent_model is not None:
        toolsets.append(build_delegation_toolset(
            ctx.workdir, ctx.subagent_model, thinking=thinking_setting,
            delegation_config=ctx.config.delegation,
            emitter=ctx.emitter, db=ctx.db, session_id=ctx.session_id,
            approvals=ctx.approvals,
            # DE-7a (#298): function profiles staff delegate sessions
            config=ctx.config,
            model_resolver=ctx.model_resolver,
            spend_ledger=ctx.spend_ledger,
            depth=ctx.delegation_depth,
            # R111 DE-8 (#485): what a fan-out assembled is graded by the same
            # fresh read-only evaluator that grades tickets.
            grader=evaluator,
            run_id=ctx.run_id,
        ))

    toolsets.append(build_web_toolset())
    if ctx.vision_model is not None:
        toolsets.append(build_vision_toolset(
            ctx.vision_model, ctx.workdir, emitter=ctx.emitter,
            models=ctx.config.models,
        ))
    toolsets.append(build_ast_toolset(ctx.workdir))
    from codingdude.cfg import build_cfg_toolset

    toolsets.append(build_cfg_toolset(ctx.workdir))
    from codingdude.mutation import build_mutation_toolset

    toolsets.append(build_mutation_toolset(ctx.workdir))
    from codingdude.profile import build_profile_toolset

    toolsets.append(build_profile_toolset(ctx.workdir))
    from codingdude.bench import build_bench_toolset

    toolsets.append(build_bench_toolset(ctx.workdir))
    from codingdude.fuzzing import build_fuzz_toolset

    toolsets.append(build_fuzz_toolset(ctx.workdir))
    toolsets.append(build_archlint_toolset(ctx.workdir, ArchLint(db=ctx.db, workdir=str(ctx.workdir))))
    toolsets.append(build_deadcode_toolset(ctx.workdir))
    toolsets.append(build_repo_map_toolset(ctx.workdir))
    toolsets.append(build_floorplan_toolset(ctx.workdir))
    toolsets.append(build_reveal_toolset(ctx.workdir))
    toolsets.append(build_knip_toolset(ctx.workdir))
    toolsets.append(build_ci_toolset(ctx.workdir))
    toolsets.append(build_audit_toolset(ctx.workdir))
    toolsets.append(build_check_toolset(ctx.workdir))
    # M11: these were implemented but never attached. rename_symbol is a
    # scripted file edit (same capability class as the edit tools);
    # worktree_merge is gated inside the toolset like other main-tree
    # mutations.
    toolsets.append(build_refactor_toolset(ctx.workdir, approvals=ctx.approvals, on_edit=ctx.on_edit))
    toolsets.append(build_worktree_toolset(ctx.workdir, approvals=ctx.approvals))

    try:
        names = merged_mcp_server_names(ctx.home, ctx.workdir)
        mcp_toolsets = load_merged_mcp_toolsets(ctx.home, ctx.workdir)
        # Pre-flight: a flaky MCP spawn must degrade to "no MCP this run",
        # not kill the run mid-flight (agent can't fix itself otherwise).
        healthy, report = await verify_mcp_toolsets(names, mcp_toolsets)
        # #464: MCP schemas are half the fixed per-request tax — measured
        # 21,228 estimated tokens over 80 tools across four servers, and they
        # rode EVERY request whether or not the run touched MCP. Marking them
        # deferred hides the definitions until the model asks for them
        # (pydantic-ai injects the `search_tools` capability itself), so the
        # tax is paid only for the servers a run actually reaches into.
        if ctx.config.models.defer_mcp_tools:
            from pydantic_ai.toolsets import DeferredLoadingToolset

            healthy = [DeferredLoadingToolset(toolset) for toolset in healthy]
        toolsets.extend(healthy)
        ctx.mcp_health = report
        if ctx.emitter is not None and any(not r['ok'] for r in report):
            ctx.emitter({'type': 'MCP_STATUS', 'servers': report})
    except Exception as exc:
        # MCP is optional: config/spawn problems degrade the run, they never
        # kill it — but they are never silent (self-review M7).
        logging.getLogger(__name__).warning(
            'MCP toolsets unavailable this run: %s', exc,
        )

    if ctx.embedder is not None:
        toolsets.append(build_semantic_toolset(
            ctx.workdir, SemanticIndex(ctx.embedder, ctx.db),
        ))

    # The plan review thinks at the evaluator's own level when it has one.
    from codingdude.config import parse_thinking

    reviewer = ctx.config.models.functions.get('evaluator')
    toolsets.append(build_planning_toolset(
        ctx.db, ctx.session_id, ctx.approvals, ctx.emitter,
        review_model=ctx.review_model,
        thinking=(
            parse_thinking(reviewer.thinking)
            if reviewer is not None and reviewer.thinking
            else thinking_setting),
        models=ctx.config.models,
    ))

    registry = SkillRegistry(ctx.home)
    toolsets.append(build_skills_toolset(registry))
    toolsets.append(build_memory_toolset(MemoryStore(ctx.db), str(ctx.workdir)))
    # R107-4 (ADR #205): the way back into compacted context. Nothing from the
    # archive enters the prompt on its own - these two tools are the search.
    toolsets.append(build_archive_toolset(
        MemoryArchiveStore(ctx.db), str(ctx.workdir),
    ))

    from codingdude.projectnotes import ProjectNoteStore, build_project_notes_toolset

    toolsets.append(
        build_project_notes_toolset(ProjectNoteStore(ctx.db), str(ctx.workdir))
    )
    toolsets.append(build_roadmap_toolset(
        RoadmapStore(ctx.db), str(ctx.workdir), session_id=ctx.session_id,
        approvals=ctx.approvals))
    toolsets.append(build_references_toolset(ctx.db, ctx.workdir))

    from codingdude.research import build_research_toolset

    toolsets.append(build_research_toolset(ctx.workdir))
    toolsets.append(build_artifacts_toolset(ctx.db, ctx.session_id))
    toolsets.append(build_execution_toolset(
        ExecutionStore(ctx.db, str(ctx.workdir)), ctx.session_id,
        evaluator=evaluator,
        approvals=ctx.approvals,
    ))

    return toolsets
