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
"""The three run seams extracted from Engine (arch review, Candidate 2).

`Engine.run` stays the sole orchestrator; these modules own the three
responsibilities it used to inline:

- `RunServices` — shared accounting (usage, budget, request limits).
- `PromptAssembler` — instructions + model settings + Agent construction.
- `HistoryManager` — load/persist/compact history + context accounting.
- `PostRunPipeline` — everything after the agent run (usage, memory
  extraction, claim verification, budget re-check).

Ordering of steps inside `Engine.run` is unchanged; these are pure
ownership moves, not behavior changes.
"""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic_ai import Agent
from pydantic_ai.capabilities import AbstractCapability, ProcessHistory
from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel

from .agent_caps import ONE_SHOT, cache_capabilities
from .capabilities import (  # supports_thinking: re-exported
    supports_thinking as supports_thinking,
)
from .capabilities import thinking_setting, will_think
from .context import (
    DEFAULT_PART_CHARS,
    ContextManager,
    mechanical_compact,
)
from .errors import ContextBudgetExhausted

logger = logging.getLogger(__name__)

# Post-run LLM passes (memory extraction, claim audit) are best-effort and
# must never wedge the run's tail: bound them.
# ponytail: flat 120s; per-model tuning only if legit audits start timing out.
_POST_RUN_LLM_TIMEOUT_S = 120

#: Tool retries one agent gets before its run stops (#502): the main agent's
#: budget, and now the subagent's too - a child used to run with pydantic-ai's
#: default of 1, so the first deterministic edit failure ended it.
TOOL_RETRIES = 5

#: Tools whose results carry verification evidence for the claims audit
#: (#312): evaluate_work/submit_verdict verdicts were invisible, so true
#: 'Evaluator verdict: PASS' claims got challenged. Review round on
#: c19464f: auto-release verdicts ride on release_ticket/update_execution_
#: step results, delegated evidence arrives as the delegate tool's final
#: report — all three added. submit_verdict is kept defensively: its
#: ToolReturnPart never persists today (the evaluator agent's messages are
#: throwaway; the verdict lands in evaluations_json), but the name is
#: evidence-shaped if that ever changes.
_AUDIT_EVIDENCE_TOOLS = frozenset({
    'shell', 'run_coverage', 'evaluate_work', 'submit_verdict',
    'release_ticket', 'update_execution_step', 'delegate',
})
#: Per-entry budget — keep the TAIL of each result: gate verdicts
#: ('7 passed', 'clean') sit at the end of long outputs; the old head
#: slice (~120 chars) hid exactly the lines that verify a claim. Honest
#: trade: for results longer than this budget the leading 'exit code: N'
#: header falls off (the old head slice always kept it) — pass/fail is
#: still visible via the tail's verdict lines; silent-success commands
#: (empty output) keep their header whole.
_AUDIT_ENTRY_CHARS = 600
#: Overall evidence window (was 4000 — one long gate output evicted
#: everything else). Newest entries survive the cap; old ones fall off,
#: matching how the final summary cites its most recent checks.
_AUDIT_WINDOW_CHARS = 12000


class RunServices:
    """Shared per-run services: DB access, config, accounting helpers.

    One home for the billing/budget seam so HistoryManager and
    PostRunPipeline don't each need a back-reference to the Engine.
    """

    def __init__(self, config, db, config_home: Path,
                 extraction_model: 'Callable[[], Model | None]',
                 budget_cap_usd: float | None = None) -> None:
        self._config = config
        self._db = db
        self._config_home = config_home
        # Extraction model resolved lazily: it can be attached to the Engine
        # after construction (tests, worker wiring).
        self._get_extraction_model = extraction_model
        self._budget_cap_usd = budget_cap_usd

    @property
    def db(self):
        return self._db

    @property
    def config(self):
        return self._config

    @property
    def config_home(self) -> Path:
        return self._config_home

    @property
    def extraction_model(self) -> Model | None:
        return self._get_extraction_model()

    def check_budget(self, session_id: str) -> None:
        """Hard-stop the session once spend crosses the cap (off by default;
        never bypassed by --yolo)."""
        if self._budget_cap_usd is None:
            return
        from .exceptions import BudgetExceeded

        totals = self._db.session_usage(session_id)
        spent = totals.get('cost_usd') or 0.0
        if spent >= self._budget_cap_usd:
            raise BudgetExceeded(spent_usd=spent, cap_usd=self._budget_cap_usd)

    def record_model_usage(self, session_id: str, model, usage) -> None:
        """Bill an auxiliary model call to the Session (self-review H6).

        Compaction, memory extraction, claim verification and fix-loop
        retries are real spend; leaving them out under-counted the cost
        meter and let the Budget Cap be exceeded.
        """
        try:
            cost = getattr(usage, 'cost', None)
            self._db.record_usage(
                session_id,
                model=str(getattr(model, 'model_name', model)),
                requests=getattr(usage, 'requests', 0) or 0,
                input_tokens=getattr(usage, 'input_tokens', 0) or 0,
                output_tokens=getattr(usage, 'output_tokens', 0) or 0,
                cost_usd=float(cost) if cost is not None else None,
            )
        except Exception:  # noqa: BLE001 - accounting must never fail a run
            logger.warning(
                'usage recording failed for session %s', session_id, exc_info=True
            )

    def ceiling_limits(self):
        """Ceilings only; the request cap stays at the library default (R94-B).

        For the one-shot post-run agents — summariser, memory extraction, claims
        auditor — which never bounded requests. Applying this run's
        `request_limit` to them would silently change their behaviour, so only
        the configured cost/token ceilings are carried.
        """
        from .limits import spend_limits

        return spend_limits(self._config.models)

    def usage_limits(self):
        """Per-run ceilings: requests, cost and tokens (R94-B #346).

        `request_limit` keeps long agentic sessions alive — pydantic-ai's
        library default of 50 kills them with 'would exceed the request_limit
        of 50'. `cost_limit` / `total_tokens_limit` are the hard stop: checked
        before the next request, so money is refused rather than narrated
        afterwards. Both are None by default — the previous behaviour exactly.

        Built by `limits.spend_limits`, which every other model-call seam in the
        run also uses, so no seam can silently omit the ceilings.
        """
        from .limits import spend_limits

        models = self._config.models
        return spend_limits(models, models.request_limit)


class PromptAssembler:
    """System instructions + model settings + Agent construction."""

    def instructions(self, services: RunServices, workdir: Path, prompt: str,
                     registry, store, embedder) -> str:
        """System instructions: base + repo map + directive layers + skills
        index (with auto-triggered bodies) + relevant Memory."""
        from .prompts import load_prompt

        instructions = load_prompt('base_instructions')

        from .guidance import (
            checks_block,
            contract_block,
            platform_block,
            short_route_block,
        )

        instructions += (platform_block(workdir) + contract_block()
                         + checks_block(workdir) + short_route_block())
        from .repo_map import build_repo_map

        repo_map_text = build_repo_map(workdir)
        if repo_map_text:
            instructions += (
                '\n\n## Repository overview (auto-generated map)\n' + repo_map_text
            )
        from .directives import build_directive_layers

        directive_layers = build_directive_layers(services.config_home, workdir)
        if directive_layers:
            instructions += '\n\n' + directive_layers

        skills_index = registry.index()
        if skills_index:
            lines = '\n'.join(
                f"- {s['name']}: {s['description']}" for s in skills_index
            )
            instructions += (
                '\n\n## Skills (procedures you can load)\n'
                'Scan this index before every response. If any skill matches the '
                'request — by name, description, or topic — call load_skill(name) '
                'BEFORE acting and follow it. Loading a matching skill is mandatory, '
                'not optional:\n'
                + lines
            )
            triggered = registry.matching(prompt)
            if triggered:
                preloaded = '\n\n'.join(
                    f"### Pre-loaded skill: {s['name']} (auto-triggered by this request)\n\n"
                    + s['body']
                    for s in triggered
                )
                instructions += (
                    '\n\n## Skills auto-triggered by this request\n'
                    'The matching skill bodies are already loaded here — follow them '
                    'now. Call load_skill only for a companion file or a different '
                    'skill from the index.\n\n' + preloaded
                )
        # R49 referential solutions: always injected (forced recall), bounded;
        # excluded from the RAG Memory block below so nothing double-injects.
        solutions = store.solutions(str(workdir))
        if solutions:
            lines = '\n'.join(f'- {s["content"][:500]}' for s in solutions)[:6000]
            instructions += (
                '\n\n## Referential solutions (solved problems; consult these '
                'before re-diagnosing a known issue, and record_solution when '
                'you solve something new):\n' + lines
            )
        if embedder is not None:
            relevant = [
                content
                for content, _score in store.retrieve_semantic(
                    embedder, str(workdir), query=prompt, kind='fact'
                )
            ]
        else:
            relevant = [
                e['content'] for e in store.retrieve(
                    str(workdir), query=prompt, kind='fact'
                )
            ]
        if relevant:
            lines = '\n'.join(f'- {c}' for c in relevant)
            instructions += (
                '\n\nMemory (durable facts from earlier sessions; respect them):\n'
                + lines
            )
        from .onboarding import onboarding_block, onboarding_needed

        if onboarding_needed(store, workdir):
            instructions += '\n\n' + onboarding_block(workdir)
        return instructions

    def model_settings(
        self, services: RunServices, resolved: Model, thinking,
    ):
        """ModelSettings for the run: timeout, token cap, thinking flag."""
        from pydantic_ai.settings import ModelSettings

        model_settings: ModelSettings = ModelSettings(timeout=300, max_tokens=65536)
        if services.config.models.max_tokens:
            model_settings['max_tokens'] = services.config.models.max_tokens
        # `off` is sent, not dropped: a model that thinks by default (the local
        # gemma) goes on thinking when the setting is merely absent.
        setting = thinking_setting(resolved, thinking)
        if setting is not None:
            model_settings['thinking'] = setting
        return model_settings

    def agent(self, resolved: Model, instructions: str, toolsets, settings=None,
              retries: int = TOOL_RETRIES, capabilities: list | None = None,
              name: str = 'agent') -> Agent:
        """The run's Agent: model + instructions + toolsets + settings.

        R25: tool retries — errors are fed back to the model (see
        codingdude.tool_errors) and only stop the run when the consecutive
        failure budget is spent. Default raised 3 -> 5 (gate diff-scope):
        deterministic edit failures (gate findings, staleness races with a
        concurrent writer) were exhausting the old budget before the model
        could re-read and adapt.
        R91 #337: `capabilities` carries the per-request context guard and
        prompt caching (see context_capabilities); empty = upstream defaults.
        """
        return Agent(
            name=name,
            model=resolved, instructions=instructions, toolsets=toolsets,
            model_settings=settings, retries=retries,
            capabilities=list(capabilities or []),
        )


def operator_model_name(resolved) -> str:
    """The name a resolved Model is configured under (for per-model limits).

    R106 #462: a failover wrapper reports `fallback:<primary>,<fallback>` as
    its model_name, which matches no catalogue entry — and `model_limit_for`
    matches by substring, so it could charge the *fallback's* window to a
    request the primary serves. The window belongs to the model that answers
    the request, which is the first one in the wrapper.
    """
    if isinstance(resolved, FallbackModel) and resolved.models:
        resolved = resolved.models[0]
    return str(getattr(resolved, 'model_name', resolved))


def failover_names(resolved) -> list[str]:
    """The fallbacks whose window this run has to respect up front (#467).

    `operator_model_name` answers the complementary question — which model
    serves the request *first*. A fallback the engine attached trims the
    request to its own window when it serves one (`FitsOwnWindow`), so it puts
    no limit on the primary and is left out. A chain built by a caller has no
    such protection, and the budget is still sized for its smallest member.
    """
    from .failover_fit import FitsOwnWindow

    models = getattr(resolved, 'models', None)
    if not isinstance(resolved, FallbackModel) or not models:
        return []
    return [
        str(getattr(m, 'model_name', m)) for m in models[1:]
        if not isinstance(m, FitsOwnWindow)
    ]


def context_manager_for(
    services: RunServices, model_name: str, *, chain: Sequence[str] = (),
    thinking_on: bool = False,
) -> ContextManager:
    """The ContextManager for a resolved model: per-model context limit
    (config override wins; see context.model_limit_for).

    One resolution for both the history pass (HistoryManager) and the
    post-run guard — the claims retry replays the full grown history and
    needs the same limit the run used (R91 #338).

    #467: `chain` is the rest of the failover chain (`failover_names`). The
    budget is the SMALLEST window in it, because a request the guard blesses
    may be served by any member: #463 sized this from the primary alone, so a
    run that failed over to a smaller model was measured against the larger
    one. With no chain the number is exactly the primary's — byte-compatible
    with the single-model case, which is the common one.

    R111: `thinking_on` raises the answer floor to the model's own completion
    allowance (`context.thinking_answer_floor`). It is a caller-supplied fact
    because only the run knows its level (`capabilities.will_think`): a model
    that will not think needs no room for it, and the floor would reserve
    tokens for an answer nobody spends.

    R112 follow-up: the floor is `context.chain_answer_floor` over the same
    `windows` — each member's allowance comes off its OWN window, because
    charging the primary's advertised cap (32,768) against the fallback's
    smaller window (128,000) refused a run both models had room for.
    """
    from .context import chain_answer_floor, model_limit_for

    models = services.config.models
    # `chain` may repeat the primary (a configuration where the fallback is the
    # same model as `main`): a repeated name resolves to the same window, so
    # one entry is the fact. Observed live as
    # `windows: [['deepseek-flash', 128000], ['deepseek-flash', 128000]]` in
    # CONTEXT_MAX_TOKENS — a chain that changes nothing, reported as a chain.
    seen: dict[str, int] = {}
    for name in (model_name, *chain):
        if name in seen:
            continue
        seen[name] = model_limit_for(
            name,
            models.context_limit
            if override_applies(models.main, name) else None,
            models.context_limits,
        )
    windows = tuple(seen.items())
    cm = ContextManager(
        model_limit=min(window for _, window in windows),
        windows=windows,
        answer_floor=(
            chain_answer_floor(windows) if thinking_on else None
        ),
    )
    cm.assume_scale()
    return cm


def override_applies(configured_main: str | None, model_name: str) -> bool:
    """Whether `models.context_limit` belongs to this model.

    The override is documented as the *main* model's window (a local
    llama.cpp `n_ctx`, say). Applied to every model, it charged a 40,960
    local window to `deepseek-flash` too, and the #462 guard refused the
    128k cloud model as if it were the 8B local one.

    So: the configured main model always takes it. Any other model the
    known-limits table recognises keeps its own window. A model nothing
    recognises (a custom endpoint, a scripted test model) takes the
    override, since it is the only figure there is. A resolved model
    reports a bare name (`qwen3-8b`) where config has `local:qwen3-8b`, so
    names are compared after the provider prefix.
    """
    from .context import known_model_limit, same_model

    if configured_main and same_model(configured_main, model_name):
        return True
    return known_model_limit(model_name) is None


def one_shot_capabilities(services: RunServices) -> list:
    """Capabilities for a one-shot agent (caching only).

    Grader, reviewer, summariser, extractor, auditor, delegate and vision
    each send a fresh conversation over the same long instructions, so they
    take `agent_caps.ONE_SHOT` (prefix-only caching). An empty list is
    exactly equivalent to passing `capabilities=None`.
    """
    return cache_capabilities(services.config.models, ONE_SHOT)


def one_shot_context_manager(
    models, model, fixed_cost_tokens: int = 0, *, thinking=None,
) -> ContextManager:
    """A ContextManager for a one-shot agent's own model (#461).

    One-shot agents carried no context accounting at all: `one_shot_capabilities`
    is caching only, so the only thing bounding a reviewer that reads the
    repository with `read_file` (up to 256 KB per call — `tools.MAX_READ_BYTES`)
    was the provider refusing it. That is exactly how #461 died: 47,224 prompt
    tokens against a 40,960 window, a review that never ran.

    This builds the same budget the main run uses, from the same per-model table
    (#463), and charges the agent's own fixed cost (its instructions, its
    prompt, the schemas of the tools it is given) so the guard measures what is
    left rather than the whole window.

    `thinking` is the setting the agent will send (None for none), so a model
    that thinks gets the same answer room here as in the main run.
    """
    from .context import chain_answer_floor, model_limit_for

    if models is None:
        # No resolved `[models]` config (tests, and callers that predate one):
        # there is no per-model fact to consult, so use the default window
        # rather than inventing one. The budget is still charged and guarded.
        cm = ContextManager()
        cm.reserve(fixed_cost_tokens)
        return cm
    name = operator_model_name(model)
    limit = model_limit_for(
        name,
        models.context_limit if override_applies(models.main, name) else None,
        models.context_limits,
    )
    cm = ContextManager(
        model_limit=limit,
        answer_floor=(
            chain_answer_floor(((name, limit),))
            if will_think(model, thinking) else None
        ),
    )
    cm.assume_scale()
    cm.reserve(fixed_cost_tokens)
    return cm


#: A single tool return above this many characters is truncated before it can
#: enter the history (R93-B). Chosen against the two existing limits: our own
#: tools self-cap far below it (shell 8k, exec 6k), while `read_file` caps at
#: 256 KB (tools.MAX_READ_BYTES) — which is ~64k tokens for one call, half a
#: 128k window. 80k chars (~20k tokens) leaves every ordinary source file fully
#: readable and stops the pathological returns: MCP dumps (github, codegraph,
#: chrome-devtools send whatever the server sends, with no cap of ours at all).
_TOOL_OUTPUT_CHARS = 80_000
_TOOL_OUTPUT_KEEP_CHARS = 40_000


def _bounded_output_capabilities() -> list:
    """Upstream capabilities for source-level tool-output bounding (R93-B).

    - `ToolOutputLimits`: truncates one oversized tool return *where it is
      produced*. Different layer from the ProcessHistory guard in
      `context_capabilities`, which reclaims *history* at request time: that
      guard cannot help with a return so large it is already over the window
      the moment it arrives.
    - `WarnOnCacheBusts`: reports a collapsed prompt-cache prefix from the
      provider's own numbers, so a silent cache miss (full price on every
      request) shows up as a log line instead of a surprise bill.

    Imported lazily: `pydantic_ai_harness` costs ~1.4s to import and the worker
    pays its boot cost on every run (R76/R78). `sys.modules` makes it a
    once-per-process cost, first agent build.

    A store is passed although the band truncates rather than spills:
    `ToolOutputLimits.before_run` refuses to run without a workspace or a store,
    and our agents deliberately have no workspace capability. No file is
    written unless a `Spill` band fires.

    A missing harness returns `[]` rather than raising: these are *extra*
    protections on top of the ProcessHistory guard, so a venv that predates the
    harness (or a future harness that moves these modules) must degrade to the
    previous behaviour, not kill every run at agent-build time.
    """
    import logging

    try:
        from pydantic_ai_harness.tool_output_limits import (
            Band,
            LocalFileStore,
            ToolOutputLimits,
            Truncate,
            TruncationStrategy,
        )
        from pydantic_ai_harness.warn_on_cache_busts import WarnOnCacheBusts
    except ImportError as exc:
        logging.getLogger(__name__).warning(
            'pydantic-ai-harness capabilities unavailable (%s) — '
            'oversized tool output is bounded only by the history guard', exc,
        )
        return []

    return [
        ToolOutputLimits(
            bands=[Band(over=_TOOL_OUTPUT_CHARS, action=Truncate(
                strategy=TruncationStrategy.head_tail,
                max_chars=_TOOL_OUTPUT_KEEP_CHARS,
            ))],
            store=LocalFileStore(),
        ),
        WarnOnCacheBusts(),
    ]


def prefill_timeout(prompt_tokens: int) -> int:
    """Seconds to wait for a model that must first read `prompt_tokens`.

    Nothing arrives while a prompt is being read. Measured on the local gemma,
    uncached: 200,000-209,000 tokens took 321-360 s to the first token, so a
    flat 300 s gave up on the very requests a large window allows. 400 tokens/s
    is under the slowest rate seen (560), and the ceiling keeps a dead cloud
    endpoint from holding a run for the time a million tokens would earn.
    """
    return min(900, 60 + prompt_tokens // 400)


class BoundMaxTokens(AbstractCapability[Any]):
    """Clamp `max_tokens` to the room the window has left (#474).

    `PromptAssembler.model_settings` asks for a flat 65,536 completion tokens
    whatever the prompt weighs. In the measured failure (2026-12-21T04:41:12Z,
    session 2bec7ce1) history 122,248 plus overhead 17,840 went out against a
    128,000 window, so the room left for an answer was a fraction of what was
    requested: the model spent it thinking, stopped on `length` with nothing
    to say, and pydantic-ai raised `OutputTokenLimitExceeded` naming 65,536 -
    a number the operator never chose and cannot find in their config.

    R109 #477: `room` can also be NEGATIVE, and the floor then sent the doomed
    request anyway with `max_tokens: 1024` — the model spent it thinking,
    stopped on `length`, and the operator was told `Model token limit (1024)
    exceeded` (trace 08:16:36Z: `room: -386, history_tokens: 108,554`). Two
    changes: a `max_tokens` is never set above the room that is left, and a
    request with no room at all is refused with the numbers.
    R109 #488: the refusal threshold is `cm.completion_floor`, not zero. A room
    of 39 is the same doomed request as a negative one, only quieter — the
    trace of 2026-12-23T06:31Z went out as `max_tokens: 39` and came back
    `Model token limit (39) exceeded`.
    `ContextBudgetExhausted` is the one exception to the fail-open contract -
    it is a deliberate refusal, not a guard error.

    `prepare_model_request` is the documented seam: it runs once per attempt,
    after the serving model is known, and its changes shape the wire request
    without persisting to history. Fail-open like the other context guards -
    a guard error must not kill a run.
    """

    id: str | None = 'bound_max_tokens'

    def __init__(self, cm: ContextManager, traced=None,
                 refuse_over_budget: bool = True):
        self._cm = cm
        self._traced = traced
        #: Only a compaction-enabled run may refuse (#477): with
        #: `models.compact_per_request = off` the operator opted out of
        #: trimming, so the provider arbitrates the over-window request.
        self._refuse_over_budget = refuse_over_budget

    def _bound(self, request_context):
        from .context import completion_limit_for

        settings = request_context.model_settings or {}
        used = self._cm.total_tokens(request_context.messages)
        room = self._cm.room_after(used)
        floor = self._cm.completion_floor
        if room < floor and self._refuse_over_budget:
            # #477/#488: the ladder has nothing left to reclaim and what
            # remains leaves less than a completable answer. Clamping to a room
            # of 39 and sending it is what produced `Model token limit (39)
            # exceeded` (trace 2026-12-23T06:31Z) after burning a full prefill
            # on an answer that cannot arrive; a negative room did the same at
            # 1024 before #477. Refuse here, where the numbers are still ours
            # to name — `room < floor` not `room <= 0`, because a tiny positive
            # room is the same doomed request wearing a quieter number.
            if self._traced:
                self._traced({
                    'type': 'CONTEXT_OVER_BUDGET',
                    'history_tokens': used,
                    'reserved_tokens': self._cm.reserved,
                    'model_limit': self._cm.model_limit,
                    'room': room,
                    'windows': [[name, window] for name, window
                                in self._cm.windows],
                })
            raise ContextBudgetExhausted(
                history_tokens=used,
                reserved_tokens=self._cm.reserved,
                model_limit=self._cm.model_limit,
                room=room,
                floor=floor,
                windows=self._cm.windows,
            )
        timeout = settings.get('timeout')
        if isinstance(timeout, (int, float)):
            needed = prefill_timeout(self._cm.model_limit - room)
            if needed > timeout:
                settings = {**settings, 'timeout': needed}
                request_context = replace(
                    request_context, model_settings=settings)
        requested = settings.get('max_tokens')
        if not requested:
            return request_context
        # Never ask for more than the room that is left: a floor applied above
        # `room` is what put a number in the provider's error that the operator
        # never chose. The floor is only consulted on the guard-opt-out path
        # (`models.compact_per_request = off`), where the operator asked for
        # the provider to arbitrate — with the guard on, room < floor has
        # already been refused above (#488).
        # Nor more than the model says it can write: the local gemma advertises
        # 32,768, was asked for 65,536 and honoured it, so a runaway thinking
        # loop cost up to 55 minutes instead of ending at the model's own cap.
        cap = completion_limit_for(
            operator_model_name(getattr(request_context, 'model', '')))
        allowed = min(requested, room if room > 0 else floor, cap or requested)
        if allowed >= requested:
            return request_context
        if self._traced:
            self._traced({
                'type': 'CONTEXT_MAX_TOKENS',
                'requested': requested,
                'allowed': allowed,
                'room': room,
                'history_tokens': used,
                'reserved_tokens': self._cm.reserved,
                'model_limit': self._cm.model_limit,
                'windows': [[name, window] for name, window
                            in self._cm.windows],
            })
        return replace(
            request_context,
            model_settings={**settings, 'max_tokens': allowed},
        )

    async def prepare_model_request(self, ctx, request_context):
        try:
            return self._bound(request_context)
        except ContextBudgetExhausted:
            # Not a guard error: a deliberate refusal to send a request that
            # provably cannot be answered (#477). It must reach the operator
            # with its numbers instead of being swallowed into a fail-open.
            raise
        except Exception as exc:  # noqa: BLE001 - guard must not kill runs
            logger.warning('max_tokens bound skipped (guard error): %s', exc)
            return request_context

    async def after_model_request(self, ctx, *, request_context, response):
        """Hold the estimate against what the provider actually counted."""
        try:
            self._cm.calibrate(
                self._cm.reserved
                + self._cm.total_tokens(request_context.messages),
                response.usage.input_tokens,
            )
        except Exception as exc:  # noqa: BLE001 - guard must not kill runs
            logger.warning('context calibration skipped (guard error): %s', exc)
        return response


def context_capabilities(
    cm: ContextManager, traced: Callable[[dict], None] | None = None, *,
    per_request: bool = True, models=None,
) -> list:
    """pydantic-ai capabilities for one run (R91 #337/#338).

    - ProcessHistory: mechanical per-request compaction (LLM-free) when the
      estimate crosses compact_at — the run-start-only maybe_compact could
      not stop mid-run growth (providers 400'd a 1.2M-token request). The
      processor is fail-open: a guard error degrades to sending the
      history unchanged, it never kills a run. Every firing emits a
      CONTEXT_COMPACTED trace event (plain dict, like CONTEXT_USAGE);
      `cleared` counts messages the pass actually changed (#477), and a
      firing that reclaimed nothing still reports `cleared: 0` — silence
      would hide a history drifting toward the provider 400 this guard
      exists to stop.
      Thresholds come from `cm`, so a run that reserved its per-request
      overhead (R106) compacts against the remaining budget, not the window.
    - Caching: the `RUN` profile from `agent_caps` — unified `cache`
      ModelSettings (cache reads at ~0.1x cost from the second request on)
      plus any provider-specific passthrough. `models` is the resolved
      `[models]` config; None contributes no cache capabilities.
    """
    caps: list = []
    if per_request:
        def _guard(messages):
            try:
                before = cm.usage(messages)
                if not before.needs_compaction:
                    return messages
                compacted, cleared = mechanical_compact(
                    messages, cm, max_part_chars=DEFAULT_PART_CHARS,
                    # #488: this guard's output is request-scoped — it shapes
                    # the wire request and is never persisted — so it is the
                    # one caller that may drop whole old turn groups when the
                    # stubbing ladder has hit its floor.
                    drop_oldest=True,
                )
                if traced:
                    after = cm.usage(compacted)
                    traced({
                        'type': 'CONTEXT_COMPACTED',
                        'cleared': cleared,
                        'dropped': len(messages) - len(compacted),
                        'before_tokens': before.total_tokens,
                        'after_tokens': after.total_tokens,
                        'model_limit': before.model_limit,
                        'reserved_tokens': before.reserved_tokens,
                        'history_budget': cm.available,
                        'history_target': cm.history_target,
                    })
                    if after.total_tokens > cm.history_target:
                        # Over the TARGET, not merely over the trigger: the
                        # target is the budget minus answer room (#488), and
                        # #477 made the pass escalate until it reaches it.
                        logger.warning(
                            'per-request compaction insufficient: ~%s tokens '
                            'vs target %s of window %s (what remains is the '
                            'live turn or a signed part)',
                            after.total_tokens, cm.history_target,
                            before.model_limit,
                        )
                return compacted
            except Exception as exc:  # noqa: BLE001 - guard must not kill runs
                logger.warning(
                    'per-request compaction skipped (guard error): %s', exc
                )
                return messages

        caps.append(ProcessHistory(_guard))
    caps.append(BoundMaxTokens(cm, traced, refuse_over_budget=per_request))
    caps.extend(cache_capabilities(models))
    caps.extend(_bounded_output_capabilities())
    return caps


#: Characters of old conversation the summariser reads (~12k tokens).
_SUMMARY_DIGEST_CHARS = 48_000


def _both_ends(text: str, limit: int) -> str:
    """`text`, or its start and end: the task as set, and where it had got to."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f'{text[:half]}\n[... middle left out ...]\n{text[-half:]}'


class HistoryManager:
    """Load, compact, persist and account for run history."""

    def __init__(self, services: RunServices) -> None:
        self._services = services

    def load(self, session_id: str) -> list:
        """Decoded, sanitized history for the session (may be empty)."""
        from .messages import decode_messages, sanitize_history

        return sanitize_history(
            decode_messages(self._services.db.load_messages(session_id))
        )

    def persist(self, session_id: str, msgs) -> None:
        from .messages import encode_messages

        self._services.db.replace_messages(
            session_id, [encode_messages([m]) for m in msgs]
        )

    def context_manager(self, model_name: str, chain: Sequence[str] = (),
                        thinking_on: bool = False):
        """The ContextManager for the resolved model: per-model context limit
        (config override wins; see context.model_limit_for).

        `chain` is the rest of a failover wrapper's models (#467); the budget
        it returns is the smallest window in it. `thinking_on` raises the
        answer floor to the model's completion allowance (R111).
        """
        return context_manager_for(
            self._services, model_name, chain=chain, thinking_on=thinking_on,
        )

    async def maybe_compact(self, history, resolved: Model, on_event,
                                session_id: str, cm: ContextManager, traced=None):
            """Compact old turns into a summary when history approaches the
            model's context window (token-based, target-driven).

            #463: the pass is TARGET-driven, not trigger-driven. One summary used
            to be the whole answer, so a history grown on a 131k model and then
            run on an 8k one came back still over budget and died at the provider
            — the switchover case. The ladder now re-measures after each round and
            repeats (bounded to two summary rounds), then hands the remainder to
            `mechanical_compact`, which is LLM-free and always gets the last word.

            #465: the chars-based proxy trigger was deleted. The per-request
            ContextManager is the single trigger — it is the size of what is
            left of the window after the run's fixed cost, so reclaim fires only
            when the history actually fits no longer.

            Returns (history, compacted?) — compacted True means history changed.
            """
            if not cm.usage(history).needs_compaction:
                return history, False

            before = cm.total_tokens(history)
            changed_any = False
            for _ in range(2):
                if len(history) < 3:
                    break
                history, changed = await self._summarise_round(
                    history, resolved, on_event, session_id, cm,
                )
                if not changed:
                    break
                changed_any = True
                if not cm.usage(history).needs_compaction:
                    break
            # The LLM-free pass is the floor of the ladder: cheap, and the
            # only thing that reclaims a history whose bulk is a handful of
            # oversized parts (a summary cannot shrink those).
            trimmed, cleared = mechanical_compact(
                history, cm, max_part_chars=DEFAULT_PART_CHARS,
            )
            if cleared:
                history, changed_any = trimmed, True
            if traced is not None:
                # Emitted even when nothing changed: a history the ladder cannot
                # reclaim (ten oversized user prompts, say) is exactly what the
                # operator must see, and a silent no-op reads as "it fitted".
                traced({
                    'type': 'CONTEXT_TRIMMED',
                    'before_tokens': before,
                    'after_tokens': cm.total_tokens(history),
                    'window': cm.model_limit,
                    'history_budget': cm.available,
                    'model': operator_model_name(resolved),
                    # False means the history is STILL over the trigger: the
                    # parts that remain are ones the ladder refuses to drop.
                    'fits': not cm.usage(history).needs_compaction,
                })
            return history, changed_any

    async def _summarise_round(self, history, resolved: Model, on_event,
                               session_id: str, cm):
        """One summarise-and-keep round. Returns (history, changed?)."""
        from pydantic_ai.messages import ModelRequest, UserPromptPart

        # Importance-based retention (R3): recent + high-importance messages
        # stay verbatim; everything else is summarised.
        keep_idx, summarise_idx = cm.plan_compaction(history)
        if not summarise_idx:
            # Everything scored as recent/high-importance (e.g. a history of
            # short user prompts): retention would keep the overflow, so fall
            # back to the last message verbatim.
            old, keep = history[:-1], history[-1:]
        else:
            old = [history[i] for i in summarise_idx]
            keep = [history[i] for i in keep_idx]
        if not old:
            return history, False
        digest = '\n'.join(
            f'- {p.content}'
            for m in old
            for p in m.parts
            if hasattr(p, 'content') and p.content
        )
        # #463: a switch TO a small local model is exactly when the run's own
        # model is least able to digest the history it has to shed. The
        # extraction slot is the configured "do the aux work" model, so the
        # trim runs there and falls back to the run's model only if unset.
        summary_model = self._services.extraction_model or resolved
        summarizer: Agent = Agent(
            name='compaction',
            model=summary_model, capabilities=one_shot_capabilities(self._services))
        off = thinking_setting(summary_model, False)
        try:
            summary_result = await summarizer.run(
                'Summarize the key facts and decisions of this conversation '
                'for continuity, in at most 500 words:\n\n'
                + _both_ends(digest, _SUMMARY_DIGEST_CHARS),
                usage_limits=self._services.ceiling_limits(),
                # Condensing text needs no reasoning, and a thinking loop here
                # would hold up the run before its first request.
                model_settings=None if off is None else {'thinking': off},
            )
        except Exception as exc:  # noqa: BLE001 - the mechanical pass still runs
            logger.warning('compaction summary failed: %s', exc)
            return history, False
        summary = summary_result.output
        self._services.record_model_usage(session_id, summary_model, summary_result.usage)
        # RAG: the summary becomes retrievable Memory, so facts that fell out
        # of the window resurface in future runs' instructions (R3).
        try:
            from .memory import MemoryStore

            MemoryStore(self._services.db).add(
                f'Compacted conversation summary: {summary}',
                scope='workdir',
                workdir=self._services.db.session_workdir(session_id) or '',
            )
        except Exception as exc:  # noqa: BLE001 - retrieval must not fail compaction
            logger.warning('compaction summary not stored as memory: %s', exc)
        compacted = [
            ModelRequest(
                parts=[UserPromptPart(content=f'[Earlier conversation, compacted]\n{summary}')]
            )
        ] + keep
        if on_event:
            from .events import CompactionCheckpoint

            on_event(
                CompactionCheckpoint(
                    kind='compaction', summarized_messages=len(old), summary=summary
                )
            )
        return compacted, True

    def persist_actual_context(self, session_id: str, result, cm) -> None:
        """Refresh the session's context snapshot with the run's final usage.

        The provider-reported input tokens of the last request are the true
        context size (instructions + full history); the estimate is the
        fallback when usage isn't reported. Accounting must never fail a run.
        """
        try:
            response = getattr(result, 'response', None)
            usage = getattr(response, 'usage', None)
            input_tokens = getattr(usage, 'input_tokens', None)
            messages = result.all_messages()
            estimated = cm.usage(messages).total_tokens
            total = (
                input_tokens
                if isinstance(input_tokens, int) and input_tokens > 0
                else estimated
            )
            self._services.db.update_session_context(
                session_id, total, cm.model_limit
            )
        except Exception as exc:  # noqa: BLE001 - accounting must never fail a run
            logger.warning('context snapshot not persisted: %s', exc)


class PostRunPipeline:
    """Everything that happens after the agent run returns."""

    def __init__(self, services: RunServices) -> None:
        self._services = services

    def record_run_usage(self, session_id: str, model_name: str, usage,
                         started, emit) -> None:
        """Bill the run (usage row + RUN_USAGE trace event with duration).

        `usage` is the combined RunUsage for EVERY request the run made
        (main + fix-loop retries, #81) — one accounting pass, no double count.
        """
        from datetime import UTC as _UTC
        from datetime import datetime as _dt

        from .telemetry import run_usage_event

        run_cost = float(usage.cost) if usage.cost is not None else None
        self._services.db.record_usage(
            session_id,
            model=model_name,
            requests=usage.requests or 0,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cost_usd=run_cost,
        )
        emit(run_usage_event(
            model_name=model_name,
            requests=usage.requests or 0,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cost_usd=run_cost,
            duration_s=(_dt.now(_UTC) - started).total_seconds(),
            pricing=self._services.config.models.pricing,
        ))

    async def extract_memory(self, session_id: str, workdir: Path,
                             emit=None) -> None:
        """Post-session pass: bank durable facts the run didn't explicitly remember
        and retire entries this session made obsolete (via `FORGET:` lines)."""
        extraction_model = self._services.extraction_model
        if extraction_model is None:
            return
        if emit:
            emit({'type': 'MEMORY_EXTRACTING'})
        from .memory import MemoryStore

        store = MemoryStore(self._services.db)
        known = store.all_entries()
        known_lines = '\n'.join(f"- {e['content']}" for e in known[:25])
        # Input is trimmed (R30): the single extraction call is latency-bound,
        # and 6k chars of transcript covers the run's tail, where the facts are.
        transcript = '\n'.join(self._services.db.load_messages(session_id))[:6000]
        agent: Agent = Agent(
            name='memory-extraction',
            model=extraction_model, capabilities=one_shot_capabilities(self._services))
        try:
            result = await asyncio.wait_for(agent.run(
                'From this conversation transcript, extract durable facts worth '
                'remembering for future sessions (preferences, project facts, '
                'decisions). One fact per line, no numbering. Do not restate a '
                'fact already in the known entries below. If a known entry became '
                'obsolete or was completed during this conversation, emit a line '
                'exactly `FORGET: <distinctive substring of that entry>` so it is '
                'deleted. Return only lines worth keeping — if none, return '
                'nothing.\n\nKnown entries:\n'
                + known_lines
                + '\n\nTranscript:\n'
                + transcript,
                usage_limits=self._services.ceiling_limits(),
            ), timeout=_POST_RUN_LLM_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — extraction must never fail a run
            logging.getLogger(__name__).warning(
                'memory extraction failed for session %s', session_id, exc_info=True
            )
            return
        if emit:
            emit({'type': 'MEMORY_EXTRACTED'})
        self._services.record_model_usage(session_id, extraction_model, result.usage)
        for line in result.output.splitlines():
            line = line.strip().lstrip('-•* ')
            if not line:
                continue
            if line.upper().startswith('FORGET:'):
                substring = line[len('FORGET:'):].strip()
                if substring:
                    store.delete_substring(substring)
                continue
            if store.duplicate_ids(line):
                continue
            store.add(line, scope='workdir', workdir=str(workdir))

    async def verify_claims(self, session_id: str, result, workdir: Path,
                            approvals, emit, resolved=None, history=None,
                            instructions=None) -> None:
        """Anti-slop: cross-check the final summary's verification claims against
        recorded tool results; re-execute explicitly claimed verifications once;
        give the model one round to address unsupported claims."""
        from pydantic_ai import Agent

        from .messages import decode_messages, encode_messages
        from .prompts import load_prompt

        extraction_model = self._services.extraction_model
        if extraction_model is None:
            return
        if emit:
            emit({'type': 'CLAIMS_CHECKING'})

        final_text = result.output
        payloads = decode_messages(self._services.db.load_messages(session_id))
        tool_results = []
        for m in payloads:
            for part in m.parts:
                name = getattr(part, 'tool_name', None)
                if name in _AUDIT_EVIDENCE_TOOLS:
                    tail = str(getattr(part, 'content', ''))[
                        -_AUDIT_ENTRY_CHARS:]
                    tool_results.append(f'{name}: {tail}')

        auditor = Agent(
            name='claims-auditor',
            model=extraction_model, capabilities=one_shot_capabilities(self._services))
        audit_prompt = (
            load_prompt('claim_check')
            + '\n\nSUMMARY:\n'
            + final_text[:3000]
            + '\n\nRECORDED COMMAND RESULTS:\n'
            + ('\n'.join(tool_results)[-_AUDIT_WINDOW_CHARS:]
               if tool_results else '(none recorded)')
        )
        try:
            audit = await asyncio.wait_for(
                auditor.run(
                    audit_prompt,
                    usage_limits=self._services.ceiling_limits(),
                ),
                timeout=_POST_RUN_LLM_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 — verification must never fail the run
            # Review finding on b3817ad: this half previously returned bare,
            # leaving CLAIMS_CHECKING with no terminal event and no log —
            # the same silent-catch class the retry half was fixed for (#23).
            logger.warning(
                'claims audit failed for session %s; claims remain unverified',
                session_id, exc_info=True,
            )
            if emit:
                emit({'type': 'CLAIMS_UNVERIFIED', 'reason': 'audit_failed'})
            return
        self._services.record_model_usage(session_id, extraction_model, audit.usage)
        unsupported = [
            line.strip().lstrip('-•* ')
            for line in audit.output.splitlines()
            if line.strip() and not line.strip().upper().startswith('CLEAN')
        ]
        if not unsupported:
            if emit:
                emit({'type': 'CLAIMS_VERIFIED'})
            return

        findings = 'The reviewer could not verify these claims:\n' + '\n'.join(
            f'- {c}' for c in unsupported
        )
        # One retry round: the model gets the findings plus the conversation so
        # far, and must back the claims with real commands or correct itself.
        # Bounded like the other post-run LLM passes (#23): unbounded, this
        # round was the 8000s post-run stall tail.
        if emit:
            emit({'type': 'CLAIMS_RETRY', 'claims': unsupported})
        # #311: the verifier does NOT run with the run's full toolsets —
        # it gets the narrowed read+shell surface (build_verifier_toolsets),
        # wrapped in the same error-feedback seam as every agent.
        from .processes import ProcessRegistry
        from .tool_errors import error_feedback_toolset

        shell_bin = shell_bin_for(self._services.config, workdir)
        registry = ProcessRegistry(
            on_event=emit, db=self._services.db, session_id=session_id,
        )
        # R91 #338: this agent replays the run's ENTIRE grown history
        # (message_history below), so it needs the per-request compaction
        # guard — without it the retry was the last place a 1.2M-token
        # request could still reach the provider 400 this guard exists to
        # stop. The RUN cache profile comes with it (the conversation is
        # re-read: the audit prompt plus the whole history).
        model_name = operator_model_name(resolved)
        # The claims-retry Agent is built without model_settings, so the model
        # thinks, or not, by its own default.
        retry_caps = context_capabilities(
            context_manager_for(
                self._services, model_name, chain=failover_names(resolved),
                thinking_on=will_think(resolved, None),
            ),
            emit,
            per_request=self._services.config.models.compact_per_request,
            models=self._services.config.models,
        )
        retry_agent: Agent = Agent(
            name='claims-retry',
            model=resolved, instructions=instructions or load_prompt('base_instructions'),
            toolsets=[error_feedback_toolset(build_verifier_toolsets(
                workdir, approvals, shell_bin, registry=registry,
            ))],
            capabilities=retry_caps,
        )
        try:
            retry = await asyncio.wait_for(
                retry_agent.run(
                    f'{findings}\nBack these claims by actually running the checks now '
                    '(use the tools), or correct your summary.',
                    message_history=(history or []) + list(result.new_messages()),
                    usage_limits=self._services.usage_limits(),
                ),
                timeout=_POST_RUN_LLM_TIMEOUT_S,
            )
            self._services.record_model_usage(session_id, resolved, retry.usage)
            self._services.db.replace_messages(
                session_id, [encode_messages([m]) for m in retry.all_messages()]
            )
            if emit:
                emit({'type': 'CLAIMS_ADDRESSED', 'response': str(retry.output)[:1500]})
        except asyncio.CancelledError:
            # #308: the drain bound cancelled the retry mid-flight (live: run
            # mY5V_HxeMdk lost its verdict exactly this way — CancelledError
            # is a BaseException, so the fall-through below never ran). Emit
            # the verdict anyway, then propagate: the task must still end
            # cancelled so the drain's cancellation gather completes.
            if emit:
                emit({'type': 'CLAIMS_UNVERIFIED', 'claims': unsupported,
                      'reason': 'cancelled'})
            raise
        except Exception as exc:  # noqa: BLE001 — best effort; report unverified either way
            logger.warning(
                'claims-retry round failed for session %s (%s: %s); claims remain '
                'unverified', session_id, type(exc).__name__, exc,
            )
        if emit:
            emit({'type': 'CLAIMS_UNVERIFIED', 'claims': unsupported})


def shell_bin_for(config, workdir: Path) -> str:
    """The shell binary for `workdir`: project config override, else the
    global default. One home for the resolution that used to be copied at
    every shell-seam call site (review finding on b3817ad)."""
    from .config import load_project_config

    return load_project_config(workdir).get('shell', config.shell.default)


def build_verifier_toolsets(workdir: Path, approvals, shell_bin: str,
                            registry=None) -> list:
    """#311: the claims-retry verifier's narrowed toolset.

    Post-terminal verification needs exactly two capabilities: read the
    tree (list_dir/read_file/grep/glob) and re-run claimed verifications
    (shell). Everything else the run carried — edit tools, delegation,
    ask cards, sandbox exec — is verification-inappropriate: the verifier
    audits a finished run and must not mutate what it audits (live: run
    mY5V_HxeMdk's full-toolset retry re-ran builds and UI probes for ~2
    minutes post-terminal)."""
    from .tools import build_shell_toolset, build_toolset

    return [
        build_toolset(workdir, read_only=True),
        build_shell_toolset(workdir, approvals, shell_bin=shell_bin,
                            registry=registry),
    ]
