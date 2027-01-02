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
"""The engine: one entry point — start a Run (Session + prompt), get an outcome.

Both frontends (web worker, headless CLI) drive this identical seam.
`run` is a flat orchestrator over the three run seams in `run_pipeline`:
PromptAssembler (instructions + Agent), HistoryManager (load/compact/
persist + context), PostRunPipeline (usage, memory, claim verification).
"""

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic_ai.models import Model
from pydantic_ai.models.fallback import FallbackModel

from .capabilities import thinking_setting, will_think
from .checkpoints import CheckpointStore
from .config import Config, ThinkingSetting, parse_thinking
from .context import ContextManager, _is_loopback
from .covering import CoverReport, covering_toolset, flush_covering
from .db import Database
from .errors import failure_text
from .failover_fit import FitsOwnWindow
from .inbox import Inbox
from .load_check import import_problems, listed, new_problems
from .operator_files import OperatorHalt
from .project_key import project_root
from .run_pipeline import (
    HistoryManager,
    PostRunPipeline,
    PromptAssembler,
    RunServices,
    context_capabilities,
    failover_names,
    operator_model_name,
    shell_bin_for,
)
from .tools import (
    GateRequired,
)
from .vision import build_run_prompt

#: How many times a failing end-of-run covering check is fed back to the agent
#: before its answer stands (#502).
MAX_COVERING_ROUNDS = 2

# Generous cap for waiting out background post-run passes before the next
# turn: each pass is already bounded by _POST_RUN_LLM_TIMEOUT_S (run_pipeline).
_POST_RUN_DRAIN_TIMEOUT_S = 300.0

# After the drain bound fires, cancelled tails get this much grace to run
# their cleanup (emit the terminal claims verdict, close up) before the
# waiter abandons them (#308).
_POST_RUN_CANCEL_GRACE_S = 10.0

# How far the overflow trim trusts the estimator's own size report (#466).
# The provider says how big the refused prompt was; dividing by our estimate
# gives a bias, and the estimate is wrong in both directions (measured
# 174,138 against a reported 153,021, and far worse the other way when a
# tool schema is dense). The band absorbs a misparse without letting one
# wrong ratio decide how much context survives.
_OVERFLOW_BIAS_MIN = 0.25
_OVERFLOW_BIAS_MAX = 4.0

# _diff_fingerprint value when `git diff HEAD` cannot run (no git, not a
# repo, commitless HEAD). Stable across calls so before/after equality
# means "no tracked-file change" (#310).
_DIFF_UNAVAILABLE = 'unavailable'

#: How often an agent is asked to repair what its run left unable to load.
_LOAD_REPAIRS = 2


def _failover_on(exc: Exception,
                 on_failover: Callable[[Exception], None] | None = None) -> bool:
    """Should this failure hand over to the fallback model? Not a spent window.

    A context overflow is a property of the REQUEST, not of the provider
    (#466): the fallback answers from a different window, so `FallbackModel`'s
    default predicate turns one oversized history into a silent escalation to
    a model that is usually remote and paid — and the trim the retry exists
    for never runs. Measured: with the default predicate armed, the injected
    400 produced a completed run on `deepseek-flash`, one local request and
    zero `CONTEXT_RETRY`. Exempting the overflow lets it reach the engine,
    which trims and retries the SAME model; a second refusal then stands,
    because a request already refused twice is not made to fit by asking
    again.

    R111 adds the second spent-window shape to the same exemption — the model
    burned the whole completion allowance without producing anything
    (`output_token_limit_from`). It is the same decision for the same reason:
    what failed is the budget this run sized, not the endpoint, and handing it
    to a paid remote model hides the failure the retry exists to fix.

    `on_failover` is called on the way to the fallback (R111, C): a failover
    that nobody can see is how a run spends four minutes answering from
    DeepSeek after every local request was refused, looking like a slow local
    model rather than a dead one.
    """
    from .errors import context_overflow_from, output_token_limit_from

    spent_window = context_overflow_from(exc) is not None
    if not spent_window:
        spent_window = output_token_limit_from(exc)
    if spent_window:
        return False
    if on_failover is not None:
        on_failover(exc)
    return True


class WithBackup(FallbackModel):
    """A function's own model, with the configured backup behind it.

    It keeps the name of the function's model: budgets, records and warnings are
    about that one. Spend is priced by the model that answered.
    """

    @property
    def model_name(self) -> str:
        return self.models[0].model_name


def _zai_fallback(model_name: str, base_url: str | None) -> Model:
    """Build the ZAI fallback model, optionally pointed at a custom endpoint."""
    from openai import AsyncOpenAI
    from pydantic_ai.providers.zai import ZaiProvider

    api_key = os.environ.get('ZAI_API_KEY')
    client = (
        AsyncOpenAI(api_key=api_key, base_url=base_url)
        if base_url
        else AsyncOpenAI(api_key=api_key)
    )
    provider = ZaiProvider(openai_client=client)
    from pydantic_ai.models.zai import ZaiModel

    return ZaiModel(model_name, provider=provider)


def _strip_provider_prefix(model: str) -> str:
    return model.split(':', 1)[1] if ':' in model else model


def _custom_provider_model(
    model_name: str, name: str, d,
) -> Model:
    """Any OpenAI-compatible endpoint: model on the provider's base_url."""
    from typing import cast

    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.profiles.openai import OpenAIModelProfile
    from pydantic_ai.providers.openai import OpenAIProvider

    from .capabilities import thinking_support_for
    from .config import provider_effective_key

    client = AsyncOpenAI(
        api_key=provider_effective_key(name, d) or 'not-set',
        base_url=d.base_url,
        # The client resends a request that timed out, twice by default. A
        # local server is still working on the first one, so each resend queues
        # another copy behind it: 900 s for one 300 s timeout.
        max_retries=0 if _is_loopback(d.base_url) else 2,
    )
    # Give the model a profile that says what its endpoint reports about
    # thinking, so the configured level is clamped to what it accepts instead of
    # 400ing (R108 #472), and `off` reaches it at all.
    support = thinking_support_for(f'{name}:{model_name}')
    profile = (
        cast(OpenAIModelProfile, support.profile())
        if support is not None else None
    )
    return OpenAIChatModel(
        model_name, provider=OpenAIProvider(openai_client=client), profile=profile,
    )


def _model_from_name(
    name: str, base_url: str | None, providers: dict | None = None,
) -> Model:
    """A model from a `provider:name` string.

    Resolution order (#212):
    1. A user-defined provider with a base_url -> OpenAI-compatible model on
       that endpoint (any provider, any endpoint).
    2. A Z.AI model with the configured endpoint: the coding-plan endpoint
       (`fallback_base_url`) rejects keys/requests sent to the standard one
       with `code 1113` (insufficient balance).
    3. pydantic-ai's infer_model (all natively supported providers).
    """
    prefix, _, model_name = name.partition(':')
    d = (providers or {}).get(prefix)
    if d is not None and getattr(d, 'base_url', None):
        return _custom_provider_model(model_name or name, prefix, d)
    if prefix == 'zai' and base_url:
        return _zai_fallback(_strip_provider_prefix(name), base_url)
    from pydantic_ai.models import infer_model

    return infer_model(name)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GateRequest:
    """A shell command the agent wanted to run; the user must decide."""

    command: str


@dataclass(frozen=True)
class RunOutcome:
    """Result of one agent run: final output, usage, cost, and terminal trace."""
    session_id: str
    output: str
    model_name: str
    status: str = 'complete'  # 'complete' | 'gate_aborted' | 'halted'
    gate: GateRequest | None = None
    # #297 DE-3: the degraded-tier summary line (None on container tier —
    # every exec result already carries the tier line).
    lane_note: str | None = None
    #: Did the run change files in the workdir? None when nobody can say: no
    #: git, or a long run, whose work is on its own branch.
    files_changed: bool | None = None
    #: What the run left unable to load, after the agent was asked to repair it.
    load_problems: tuple[str, ...] = ()
    #: #496: the covering report flushed before the run counted as done, when
    #: edits were still pending. None when the last group was already checked.
    covering: CoverReport | None = None


@dataclass(frozen=True)
class PhaseTransition:
    """DE-7b (#299): a phase boundary — the next run starts a fresh session
    under the target function's profile, seeded with the handoff artifact.
    `model` is None for a return to the main profile (the caller's model
    argument resolves normally); `function` is None on that same return."""

    function: str | None
    handoff: str
    model: Model | None = None
    thinking: ThinkingSetting | None = None
    overlay: str | None = None


def tree_state(workdir: Path) -> str | None:
    """A fingerprint of every file git does not ignore; None without git.

    Wider than `Engine._diff_fingerprint`, which arms the claims audit: a new
    file and a commit count here as well, because this one is told to the user.
    """
    import hashlib
    import subprocess

    digest = hashlib.sha256()
    try:
        for args in (['rev-parse', 'HEAD'], ['diff', 'HEAD'],
                     ['ls-files', '-z', '--others', '--exclude-standard']):
            out = subprocess.run(['git', *args], cwd=workdir, capture_output=True,
                                 timeout=30)
            if out.returncode != 0:
                return None
            digest.update(out.stdout + b'\0')
        for name in filter(None, out.stdout.split(b'\0')):
            stat = (workdir / os.fsdecode(name)).stat()
            digest.update(f'{stat.st_size} {stat.st_mtime_ns}\n'.encode())
    except (OSError, subprocess.SubprocessError):
        return None
    return digest.hexdigest()


def _ends_with_pending_request(messages) -> bool:
    """True when the history already carries an unanswered model request.

    `agent.iter(None, message_history=...)` continues that conversation — the
    form a retry needs, because a mid-run history already contains the user
    turn (#466); re-supplying the prompt would open a second user turn and make
    the model redo work it had already done.
    """
    from pydantic_ai.messages import ModelRequest

    return bool(messages) and isinstance(messages[-1], ModelRequest)


@dataclass
class PreparedRun:
    """Stage output of _prepare_history: model + history + context manager."""

    resolved: Model
    model_name: str
    history: list
    cm: ContextManager


@dataclass
class AgentSpec:
    """Stage output of _assemble_agent: what _run_agent consumes."""

    agent: object
    run_prompt: str | list
    instructions: str
    toolsets: list
    history: list
    # R91 #337: the run's context capabilities (per-request compaction
    # guard + prompt caching). The fix loop's retry agent reuses the same
    # list — its message_history is the grown main-run history, so an
    # unguarded retry would re-ship the over-limit payload the guard stops.
    capabilities: list | None = None
    #: The run's ModelSettings, for the same reason: a fix-loop retry without
    #: them ignored the configured thinking level, `off` included.
    settings: object = None


def _utcnow():
    from datetime import UTC, datetime

    return datetime.now(UTC)


class Engine:
    """Agent runtime: wires model, tools, approvals, and persistence into run()."""
    def __init__(
        self,
        config: Config,
        db: Database,
        extraction_model: Model | None = None,
        budget_cap_usd: float | None = None,
        embedder=None,
    ):
        self._config = config
        self._db = db
        # Cheap model that extracts missed facts into Memory post-session.
        # Set through the public `extraction_model` property, never poked directly.
        self._extraction_model = extraction_model
        # Optional hard-stop on session spend. Survives --yolo by design.
        self._budget_cap_usd = budget_cap_usd
        # Optional embedder: enables the semantic_search tool + semantic Memory.
        self.embedder = embedder
        # Checkpoint store: per-turn file snapshots before agent edits.
        self.checkpoints = CheckpointStore(
            self._config_home(),
            max_per_session=50,
            max_age_days=30,
        )
        # The three run seams (arch review Candidate 2): shared services +
        # prompt / history / post-run ownership.
        self._services = RunServices(
            config, db, self._config_home(),
            extraction_model=lambda: self._extraction_model,
            budget_cap_usd=budget_cap_usd,
        )
        self._prompts = PromptAssembler()
        self._history = HistoryManager(self._services)
        self._post = PostRunPipeline(self._services)
        # Background post-run tails, keyed by session (drained before the
        # next turn so extraction lands before it can matter).
        self._pending_post_run: dict[str, asyncio.Task] = {}
        #: Where a failover is reported (R111): the current run's tracer, or
        #: None outside a run. `build_model` builds the chain once at boot,
        #: long before any run exists, so the predicate reads it here.
        self._failover_sink: Callable[[dict], None] | None = None

    def build_model(
        self, main: Model | str | None = None, fallback: Model | str | None = None
    ) -> Model:
        """Wrap the primary model with the configured failover.

        The fallback is a safety net, not a requirement: if its provider
        credentials are missing, it is dropped with a warning instead of
        blocking every run.
        """
        primary = main or self._config.models.main
        fallback_name = fallback or self._config.models.fallback
        base_url = self._config.models.fallback_base_url
        providers = self._config.providers
        if isinstance(primary, str) and (
                primary == fallback_name or not (fallback or self._has_backup())):
            # Failing over to the model that just failed would only repeat the
            # request.
            return _model_from_name(primary, base_url, providers)
        # The fallback is a safety net: build the primary first (its failure
        # is a real error), then the fallback — a fallback that cannot be
        # constructed is dropped with a warning, keeping the primary run.
        primary_model = (
            primary if isinstance(primary, Model)
            else _model_from_name(primary, base_url, providers)
        )
        try:
            fallback_model = (
                fallback_name
                if isinstance(fallback_name, Model)
                else _model_from_name(fallback_name, base_url, providers)
            )
            # The run is budgeted for the primary's window; the fallback trims
            # to its own when it is the one that serves a request.
            return self._chain(FallbackModel, primary_model, fallback_model)
        except Exception as exc:  # noqa: BLE001 — any fallback-construction failure
            logger.warning(
                'fallback model unavailable (%s); running without failover', exc)
            return primary_model

    def _has_backup(self) -> bool:
        """Settings writes "No backup" as the main model being its own."""
        return self._config.models.fallback != self._config.models.main

    def _chain(self, kind: type[FallbackModel], primary: Model, backup: Model) -> Model:
        return kind(
            primary,
            FitsOwnWindow(backup, self._config.models, self._note_fitted),
            fallback_on=lambda exc: _failover_on(
                exc, lambda e: self._note_failover(
                    e, primary.model_name, backup.model_name)),
        )

    def function_model(self, name: str) -> Model:
        """The model a function names, with the configured backup behind it.

        Only the main chain had one, so a helper or an evaluator whose model was
        down failed its job while the backup sat idle. The jobs around a run
        (memory extraction, summaries) keep none: they have a fallback of their
        own, and must not spend on a paid model with nobody watching.
        """
        lineup = self._config.models
        model = _model_from_name(
            name, lineup.fallback_base_url, self._config.providers)
        if not self._has_backup() or name == lineup.fallback:
            return model
        try:
            backup = _model_from_name(
                lineup.fallback, lineup.fallback_base_url, self._config.providers)
        except Exception as exc:  # noqa: BLE001 - a missing safety net is no error
            logger.warning('no backup for %s: %s', name, exc)
            return model
        return self._chain(WithBackup, model, backup)

    @property
    def extraction_model(self) -> Model | None:
        return self._extraction_model

    @extraction_model.setter
    def extraction_model(self, model: Model | None) -> None:
        self._extraction_model = model

    async def review(self, session_id: str) -> str:
        """Public review entry point: findings, or the CLEAN verdict.

        Runs on the extraction model when set (worker), else the
        configured subagent model. Never raises for model trouble — and never
        reports it as clean either: `review_diff_findings` returns a loud
        `REVIEW FAILED — …` string on a failure, which passes through the
        fallback below untouched because it is truthy. Only a genuinely empty
        finding set becomes the CLEAN verdict (the #266 class: a reviewer that
        never ran must not be indistinguishable from one that found nothing).

        #361: a review is a real agent run that spends real money, so it is
        traced under the session it reviews — the panel would otherwise insist
        no review had ever run. The config default decides here (the server
        spawns `--review <sid>` with no telemetry flag)."""
        from .tracing import configure_tracing

        configure_tracing(self._config, session_id=session_id)
        takeovers: list[dict] = []
        self._failover_sink = takeovers.append
        try:
            findings = await self.review_diff(session_id)
        finally:
            self._failover_sink = None
        findings = findings or 'CLEAN — no findings'
        used = next((e for e in takeovers if e['type'] == 'MODEL_FAILOVER'), None)
        if used:
            findings += (f"\n\n(Reviewed by the backup model {used['backup']}: "
                         f"{used['model']} did not answer.)")
        return findings

    def _build_subagent_model(self) -> Model | None:
        """The cheap model Subagents run on; None if its provider isn't configured.

        Uses _model_from_name (#212) so user-defined providers resolve for
        the subagent/extraction slots exactly as they do for the main run.
        """
        try:
            return self.function_model(self._config.models.subagent)
        except Exception as exc:  # noqa: BLE001 — missing credentials etc.
            logger.warning('subagent model unavailable (%s); delegation disabled', exc)
            return None

    def _build_review_model(self) -> Model | None:
        """The model reviews run on: the evaluator's own when one is set.

        Reviews already think at the evaluator's level, but ran on the helpers'
        model even when the evaluator had been given a different one.
        """
        entry = self._config.models.functions.get('evaluator')
        if entry is not None and entry.model:
            try:
                return self.function_model(entry.model)
            except Exception as exc:  # noqa: BLE001 — missing credentials etc.
                logger.warning(
                    'evaluator model unavailable (%s); reviewing on the '
                    'subagent model', exc)
        return self._extraction_model

    def _config_home(self) -> Path:
        from .config import config_home

        return config_home()

    async def review_diff(self, session_id: str) -> str:
        """On-demand review of the Session's BRANCH diff vs the merge-base (UI button; R92 #339)."""
        from .functions import resolve_function_config
        from .planning import review_diff_findings

        return await review_diff_findings(
            self._db, session_id, self._config_home(),
            self._build_review_model() or self._build_subagent_model(),
            thinking=parse_thinking(
                (resolve_function_config(self._config, 'evaluator') or (None, None))[1]),
            models=self._config.models,
        )

    def approve_pattern(self, session_id: str, command: str) -> str:
        """Record a Pattern Approval for the rest of the Session (UI calls this)."""
        from .approvals import ApprovalPolicy

        policy = ApprovalPolicy()
        pattern = policy.pattern_for(command)
        self._db.record_pattern_approval(session_id, pattern)
        return pattern

    def _scrubbed(self) -> dict:
        from .tools import scrubbed_env

        return scrubbed_env()

    def _diff_fingerprint(self, workdir: Path) -> str:
        """A stable fingerprint of the working tree's tracked-file delta:
        sha256 of `git diff HEAD` stdout (#310). 'unavailable' when git is
        missing, the workdir is not a repo, or HEAD does not exist yet
        (commitless scratch workdirs) — stable, so before/after equality
        then correctly means "no tracked-file change happened here"."""
        import hashlib
        import subprocess

        try:
            result = subprocess.run(
                ['git', 'diff', 'HEAD'], cwd=workdir,
                capture_output=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return _DIFF_UNAVAILABLE
        if result.returncode != 0:
            return _DIFF_UNAVAILABLE
        return hashlib.sha256(result.stdout).hexdigest()

    def _make_tracer(self, session_id: str, workdir: Path, trace: bool, emit,
                     run_id: str | None = None):
        """The per-run event sink: trace JSONL + render capture + UI emit.

        R79 #291: the trace and UI paths are separate sinks. The UI emit
        always receives the raw per-token event; the trace path coalesces
        streaming deltas when config.trace.deltas == 'compact' (the default),
        and appends every event directly in 'full' mode.
        """
        trace_file = self._config_home() / 'traces' / f'{session_id}.jsonl'
        trace_cfg = self._config.trace
        coalescer = None
        if trace and trace_cfg.deltas != 'full':
            import time

            from codingdude.traces import DeltaCoalescer

            coalescer = DeltaCoalescer(
                trace_file,
                flush_bytes=trace_cfg.flush_bytes,
                flush_ms=trace_cfg.flush_ms,
                now=time.monotonic,
            )

        def traced(event: dict) -> None:
            from codingdude.traces import append_trace_line

            if run_id is not None:
                # R31 provenance: every trace event names the run that
                # produced it, so forensics survive server bounces.
                event = {**event, 'run_id': run_id}
            if trace:
                # Single atomic append per line (#79): concurrent writers
                # (engine tracer + trace_terminal) must never interleave.
                if coalescer is not None:
                    coalescer.append(event)
                else:
                    append_trace_line(trace_file, event)
            if event.get('type') == 'RENDER_CAPTURED' and session_id:
                # R1: capture hook auto-register — persist the render with
                # session provenance; failures never fail the run.
                try:
                    rel = str(event.get('path', ''))
                    image = (workdir / rel).stat()
                    self._db.record_render(
                        session_id, rel, bytes_=image.st_size, mtime=int(image.st_mtime),
                    )
                except OSError:
                    pass
            if emit:
                emit(event)

        return traced

    def _with_failover(self, primary: Model) -> Model:
        """Wrap a caller-resolved model with the configured failover.

        R106 #462: `FallbackModel` is constructed only in `build_model`, and
        both frontends resolve the model themselves and hand it in — so the
        real path returned a bare model and the configured fallback never saw
        a request (probe: TestModel in, TestModel out). One construction site
        is kept deliberately: `build_model` already owns the policy of
        dropping an unbuildable fallback with a warning.
        """
        if isinstance(primary, FallbackModel):
            return primary
        return self.build_model(main=primary)

    def _note_fitted(self, event: dict) -> None:
        """Trace a failover that had to shrink the request, if a run is on."""
        if self._failover_sink is not None:
            self._failover_sink(event)

    def _note_failover(self, exc: Exception, model: str = 'the model',
                       backup: str = 'the backup model') -> None:
        """Record that a request went to the fallback, not the primary (R111).

        A failover is invisible by construction: `FallbackModel` swallows the
        primary's failure and returns the other model's answer, so the run looks
        healthy while every local request was refused and a remote model paid.
        Measured: 29 consecutive `400`s from the local endpoint, each answered
        by DeepSeek, with nothing in the trace to say so — the operator read the
        slowness as the local model thinking.

        Logged as a warning (it is a degraded run, and the worker log is what
        survives when no trace is attached) and emitted as `MODEL_FAILOVER` into
        the current run's trace when there is one.
        """
        from .errors import context_overflow_from, output_token_limit_from

        text = str(exc).strip() or type(exc).__name__
        logger.warning('%s failed, using the backup %s: %s', model, backup, text[:400])
        sink = self._failover_sink
        if sink is None:
            return
        sink({
            'type': 'MODEL_FAILOVER',
            'model': model,
            'backup': backup,
            'error': text[:400],
            'error_type': type(exc).__name__,
            # The two spent-window shapes never reach the fallback
            # (`_failover_on`), so this is always False in practice; reported
            # because a fallback taken on a budget failure would be a defect.
            'context_overflow': context_overflow_from(exc) is not None,
            'output_token_limit': output_token_limit_from(exc),
        })

    def _resolve_run_model(
        self, model: Model | str | None,
        image_path: Path | None, vision_model: Model | None,
        role: str | None = None,
    ) -> Model:
        """The model this run executes on: explicit override > image-vision >
        the role's model > configured main (+failover).

        R114: an explicit `[models.functions.<role>] model` is the role's
        model — the same entry that carries its thinking level, so the two
        can no longer disagree about which model a role uses.
        """
        from .functions import resolve_function_config

        role_model: str | None = None
        if role is not None and role != 'main':
            resolved_role = resolve_function_config(self._config, role)
            if resolved_role is not None:
                role_model = resolved_role[0]
        if isinstance(model, Model):
            resolved = self._with_failover(model)
        elif isinstance(model, str):
            resolved = self.build_model(main=model)
        elif role_model:
            resolved = self.build_model(main=role_model)
        else:
            resolved = self.build_model()
        if image_path is not None and vision_model is not None:
            # Not wrapped: the configured text fallback is not known to accept
            # images, and a fallback that cannot read the picture fails worse
            # than an honest vision error (R106 #462).
            resolved = vision_model
        return resolved

    async def _run_fix_loop(
        self, session_id: str, resolved: Model, instructions: str, toolsets,
        history: list, result, workdir: Path, test_command: str, shell_bin: str,
        max_test_iterations: int, emit, lane=None, capabilities: list | None = None,
        settings=None,
    ) -> tuple[object, list]:
        """Fix-until-green: run the tests, feed failures back, repeat.

        Returns (final_result, usages): every model request's usage — the main
        run's plus each retry's — so #81 can bill the whole sequence exactly
        once in _finalize_run. Retries deliberately do NOT record usage here:
        doing so double-billed the last retry and lost the main run's tokens.
        """
        from .tools import run_captured, shell_argv

        usages = [result.usage] if result is not None else []
        for _ in range(max_test_iterations):
            if lane is not None and lane.sandbox_ready:
                # #297 DE-3: test runs are shell work — they execute inside
                # the lane's container, and pass/fail parses from the shared
                # core's 'exit <code>' summary.
                from .lane import exit_code_of

                out = await lane.run(test_command)
                code = exit_code_of(out)
                test_out = out[:4000]
                passed = code == 0
            else:
                cap = await run_captured(
                    shell_argv(test_command, shell_bin),
                    cwd=workdir, timeout=600, env=self._scrubbed(),
                )
                if cap is None:
                    break
                test_out = cap.combined[:4000]
                passed = cap.code == 0
            if emit:
                emit({'type': 'TEST_RUN', 'passed': passed, 'output': test_out})
            if passed:
                break
            retry_agent = self._prompts.agent(
                resolved, instructions, toolsets, settings, retries=1,
                capabilities=capabilities, name='fix-loop',
            )
            history = history + list(result.new_messages()) if result else history
            failure_text = (
                'The test suite is still failing. Output:\n' + test_out + '\n'
            )
            import asyncio as _asyncio

            from .codegraph_boot import refresh_codegraph_index

            if emit:
                emit({'type': 'INDEX_REFRESHING'})
            refreshed = await _asyncio.to_thread(refresh_codegraph_index, workdir)
            if emit:
                emit({'type': 'INDEX_REFRESHED', 'ok': refreshed is not None})
            result = await retry_agent.run(
                failure_text
                + 'Fix the failures. Do not declare success until the tests pass.',
                message_history=history,
                # R94-B #346: the fix loop is part of the same run and its
                # usage is billed into it, so it must respect the run ceilings
                # too. Ceilings only — its request cap stays the library
                # default, so a run that configures nothing is unchanged.
                usage_limits=self._services.ceiling_limits(),
            )
            usages.append(result.usage)
            self._history.persist(session_id, result.all_messages())
            self._services.check_budget(session_id)
        return result, usages

    async def _repair_load(
        self, session_id: str, prepared: PreparedRun, agent_spec: AgentSpec,
        result, workdir: Path, before: frozenset[str] | None, emit,
    ) -> tuple[object, list, list[str]]:
        """Hand back what the run left unable to load, before it counts as done.

        Returns (result, usages of the extra requests, what is still broken).
        It ends early when a round repaired nothing: asking a third time for
        what two answers did not give only costs time.
        """
        usages: list = []
        found: list[str] = []
        for round_ in range(_LOAD_REPAIRS + 1):
            previous = found
            found = new_problems(
                before, await asyncio.to_thread(import_problems, workdir))
            if found or previous:
                emit({'type': 'LOAD_CHECK', 'ok': not found, 'problems': found})
            if not found or found == previous or round_ == _LOAD_REPAIRS:
                break
            agent = self._prompts.agent(
                prepared.resolved, agent_spec.instructions, agent_spec.toolsets,
                agent_spec.settings, retries=1,
                capabilities=agent_spec.capabilities, name='load-repair',
            )
            ask = (
                'This is an automatic check, not the user. After your changes '
                f'these files no longer load:\n{listed(found)}\n'
                'Repair this now: keep what the user asked for, and update what '
                'still relies on the old name or file. Then give your final '
                'summary of the whole task again, this repair included.')
            try:
                result = await agent.run(
                    ask, message_history=result.all_messages(),
                    usage_limits=self._services.ceiling_limits(),
                )
            except Exception as exc:  # noqa: BLE001 - the work itself is done
                # A dead model or the stop file ends the repair, not the run:
                # its answer stands, and what is broken is said next to it.
                emit({'type': 'LOAD_CHECK', 'ok': False, 'problems': found,
                      'repair_failed': failure_text(exc)})
                break
            usages.append(result.usage)
            self._history.persist(session_id, result.all_messages())
            self._services.check_budget(session_id)
        return result, usages, found

    async def run(
        self,
        *,
        prompt: str,
        workdir: Path,
        session_id: str | None = None,
        model: Model | str | None = None,
        on_event: Callable[[object], None] | None = None,
        approvals=None,
        subagent_model: Model | None = None,
        emit: Callable[[dict], None] | None = None,
        trace: bool = True,
        fix_loop: bool = False,
        test_command: str = 'pytest -q',
        max_test_iterations: int = 3,
        image_path: Path | None = None,
        vision_model: Model | None = None,
        run_id: str | None = None,
        long_run: str | None = None,
        telemetry: bool | None = None,
        inbox: Inbox | None = None,
    ) -> RunOutcome:
        """Flat orchestrator: each stage is a private method; no logic here."""
        if long_run is not None and long_run not in ('assisted', 'unattended'):
            # REQ-6: autonomy levels are explicit — an unknown value is a
            # caller error, never a silent default to interactive.
            raise ValueError(
                f"unknown long_run level {long_run!r} — use 'assisted' or "
                "'unattended'"
            )
        session_id, created_session = self._ensure_session(session_id, workdir, prompt)

        # R100 #361: tracing is configured here, not in the worker, because this
        # is the first point where the run's own identity exists. Headless
        # (`cli.py`) and eval replay mint their session id in the line above, so
        # a worker-side call could only ever attribute the callers that already
        # know theirs - which is how three of the four entry points ended up
        # with no spans. Never raises: an absent collector is no traces, not a
        # dead run (tracing.configure_tracing).
        from .tracing import configure_tracing

        configure_tracing(
            self._config, enabled=telemetry, session_id=session_id, run_id=run_id,
        )

        # #301: boot (project scaffold + codegraph index sync — subprocess calls,
        # so the loop stalled for their whole duration) used to run inline
        # *after* the drain, serially: the boot time was added to the post-run
        # tail's wall clock and the loop was blocked while it ran. It now runs
        # on a worker thread, concurrently with the drain. Boot and the tail
        # touch different state — the tail extracts memory and audits claims,
        # boot creates scaffold files (never modifying an existing one, per
        # scaffold.py's contract) and syncs `.codegraph`, which the tail does
        # not refresh — so neither can observe the other.
        # Boot cannot raise into this frame either: `boot_codegraph` converts a
        # dead or wedged CLI into a status dict and `_boot_project` guards the
        # rest (probed: an exploding runner yields {'status': 'failed',
        # 'reason': 'OSError: ...'}; making `codegraph_boot._has_healthy_index`
        # raise the `PermissionError` an unreadable `.codegraph` would raise —
        # the unguarded probe a review found — yields the same shape from the
        # `_boot_project` guard, pinned by a test).
        boot_task = asyncio.create_task(
            asyncio.to_thread(self._boot_project, workdir)
        )
        try:
            # Wait out the previous turn's background post-run passes so memory
            # extraction lands before this prompt is assembled.
            await self._drain_pending_post_run()
            boot_event = await boot_task
        except BaseException:
            # A cancel here must not leave unretrieved tasks behind: the thread
            # cannot be interrupted, but the gather closes the window where a
            # worker raising something `except Exception` does not cover would
            # surface as an unretrieved exception long after this frame is gone.
            boot_task.cancel()
            try:
                await asyncio.gather(boot_task, return_exceptions=True)
            except BaseException:  # noqa: BLE001 - already propagating
                pass
            raise

        boot_event = self._attach_onboarding(boot_event, workdir)
        traced = self._make_tracer(session_id, workdir, trace, emit, run_id=run_id)
        # #310: the claims-audit gate is run-scoped. Two signals arm it:
        # edit-tool events this run produced, and any movement of the
        # tracked-file diff between now and run end (shell-mediated work).
        # A standing dirty file alone (ROADMAP-by-convention repos) arms
        # nothing — a turn that changed nothing gets no audit.
        # #301: this is deliberately NOT folded into the boot overlap above.
        # The fingerprint must be taken after the drain, not beside it: the tail
        # it waits out can itself shell out (the claims-retry agent gets a shell
        # tool), so a concurrent hash could capture the tree mid-tail and either
        # arm the gate for a turn that changed nothing or miss the tail's
        # revert. Off-loop is the win that matters here; overlap is not.
        diff_before = await asyncio.to_thread(self._diff_fingerprint, workdir)
        tree_before = await asyncio.to_thread(tree_state, workdir)
        load_before = await asyncio.to_thread(import_problems, workdir)
        run_touched: list[str] = []

        # #297 DE-3: the long-run lane — one container-tier sandbox when
        # Docker is usable, an honestly-degraded host tier otherwise. The
        # LANE event is the run's start banner and tier line (trace + UI).
        lane = None
        if long_run is not None:
            from .lane import LongRunLane
            from .longrun import publish_branch, risk_digest, validate_level

            # DE-6 (#300): the run request is the single source of truth —
            # the policy's work mode and publish authorization derive from
            # it, never from config or ambient state.
            validate_level(long_run)
            publish = long_run == 'unattended'
            if approvals is not None:
                approvals.mode = long_run
                approvals.publish_authorized = publish
            lane = await LongRunLane.create(workdir, run_id, policy=approvals)
            traced(lane.event)
            tier = lane.tier if lane is not None else 'host'
            traced({
                'type': 'LONG_RUN', 'level': long_run, 'tier': tier,
                'publish_branch': publish_branch(run_id),
                'publish': (
                    'preauthorized' if publish
                    else 'gate-card-at-convergence'),
                'risks': risk_digest(long_run, tier, publish),
            })

        started = _utcnow()
        # R111: a fallback taken during this run is reported through the run's
        # own tracer (see `_note_failover`), and cleared here so a later
        # non-run model call cannot emit into a finished run.
        self._failover_sink = traced
        try:
            self._services.check_budget(session_id)
            # DE-7b (#299): a phase boundary resets the session — fresh
            # history, profile model, handoff-seeded prompt.
            phase = self._detect_phase(session_id, workdir)
            prepared = await self._prepare_history(
                session_id, prompt, model, image_path, vision_model,
                traced, boot_event, phase=phase,
            )
            cp_holder: list[str] = []

            def capture_for_checkpoints(abs_path: Path) -> None:
                if not cp_holder:
                    cp_holder.append(self.checkpoints.begin(session_id))
                self.checkpoints.capture_file(session_id, cp_holder[0], workdir, abs_path)

            def on_edit_dispatch(ec: dict) -> None:
                if ec.get('type') == 'EDIT_APPLIED':
                    run_touched.append(str(ec.get('path', '')))
                traced(ec)
                if on_event:
                    on_event(ec)

            # R93-A: delegations share this run's usage accumulator, so their
            # spend is inside `result.usage`. The ledger lets the run's own
            # usage row be charged the remainder — one row per slice of spend,
            # so `session_usage` (what the Budget Cap reads) does not double it.
            from .delegation import DelegatedSpend

            spend_ledger = DelegatedSpend()
            agent_spec = await self._assemble_agent(
                session_id, workdir, prompt, prepared, boot_event,
                image_path=image_path,
                approvals=approvals, subagent_model=subagent_model,
                vision_model=vision_model, fix_loop=fix_loop,
                test_command=test_command,
                on_edit=on_edit_dispatch, capture=capture_for_checkpoints,
                traced=traced, lane=lane, phase=phase,
                spend_ledger=spend_ledger, run_id=run_id, on_event=on_event,
            )
            try:
                result = await self._run_agent(
                    agent_spec.agent, agent_spec.run_prompt, prepared.history,
                    prepared.model_name, traced,
                    cp_holder=cp_holder,
                    persist=lambda msgs: self._history.persist(session_id, msgs),
                    stream=emit is not None,
                    usage_limits=self._services.usage_limits(),
                    cm=prepared.cm,
                    on_overflow=lambda exc: self._trim_after_overflow(
                        session_id, prepared, exc, traced,
                    ),
                    inbox=inbox,
                )
                # #496/#502: the covering report reaches the agent before its
                # answer stands, not after the run is over and nobody reads it.
                result, covering_usages, covering_report = (
                    await self._covering_feedback(
                        result, agent_spec, session_id, prepared,
                        traced, emit=emit, cp_holder=cp_holder, inbox=inbox,
                    )
                )
            except GateRequired as gate:
                # ADR-0003: unattended runs abort on gates. The Session keeps
                # its prior turns; after approval the next run re-issues.
                return RunOutcome(
                    session_id=session_id,
                    output=f'gate required: {gate.command}',
                    model_name=prepared.model_name,
                    status='gate_aborted',
                    gate=GateRequest(command=gate.command),
                )
            except OperatorHalt as halt:
                # REQ-5 (#295): AGENT_STOP present at the workdir root — the
                # operator pulled the kill switch. End the run truthfully;
                # the worker maps status 'halted' to the WORKER_HALTED
                # terminal event and a non-zero exit.
                return RunOutcome(
                    session_id=session_id,
                    output=str(halt),
                    model_name=prepared.model_name,
                    status='halted',
                )

        except Exception:
            # A run that died before producing anything leaves no husk Session.
            if created_session and not self._db.load_messages(session_id):
                self._db.delete_session(session_id)
            raise
        finally:
            # #297: the idle container goes at run end; the worktree/branch
            # (the run's work product) stays. Best-effort, never raises.
            self._failover_sink = None
            if lane is not None:
                await lane.cleanup()
            # #506: the sandbox copies the agent created in this task are
            # removed on the exit path, abort and error included.
            spec = locals().get('agent_spec')
            if spec is not None:
                from .sandbox import cleanup_created_sandboxes

                copies = cleanup_created_sandboxes(spec.toolsets, workdir)
                kept = [c for c in copies if 'kept' in c]
                if kept:
                    # #517: a copy with work that is not on main is kept, and
                    # named, never dropped silently.
                    logger.warning(
                        'sandbox copies kept at run exit: %s', ', '.join(kept))

        self._failover_sink = traced  # the repair turns are still this run
        try:
            return await self._finalize_run(
                session_id, workdir, result, prepared, agent_spec,
                approvals=approvals, fix_loop=fix_loop, test_command=test_command,
                max_test_iterations=max_test_iterations, emit=emit, traced=traced,
                started=started, lane=lane, diff_before=diff_before,
                tree_before=tree_before, load_before=load_before,
                run_touched=run_touched, spend_ledger=spend_ledger,
                covering_report=covering_report,
                covering_usages=covering_usages,
            )
        finally:
            self._failover_sink = None

    def _detect_phase(
        self, session_id: str, workdir: Path,
    ) -> PhaseTransition | None:
        """DE-7b (#299): a phase boundary fires when the active attempt's
        next non-done step staffs a DIFFERENT function than the session's
        recorded phase — including the return to main when a tagged phase
        ends. Sessions with no tagged work never transition (byte-compat).
        """
        from .execution import ExecutionStore
        from .functions import function_spec, resolve_function_config

        store = ExecutionStore(self._db, str(workdir))
        nxt = store.next_phase(session_id)
        target = nxt['function'] if nxt else None
        current = self._db.session_phase(session_id)
        if target == current:
            return None
        if target is None and current is None:
            return None  # untagged-forever: byte-compatible with today
        if target is None:
            # tagged phase ended: back to the main profile, fresh session
            return PhaseTransition(
                function=None,
                handoff=store.phase_handoff(nxt) if nxt else '',
            )
        spec = function_spec(target)
        resolved = resolve_function_config(self._config, target)
        if resolved is None or spec is None:  # pragma: no cover - registry
            return None
        model_name, thinking_str = resolved
        model = self.build_model(main=model_name)
        return PhaseTransition(
            function=target, model=model,
            thinking=thinking_setting(model, thinking_str),
            overlay=spec.overlay,
            handoff=store.phase_handoff(nxt) if nxt is not None else '',
        )

    def _ensure_session(
        self, session_id: str | None, workdir: Path, prompt: str,
    ) -> tuple[str, bool]:
        """The Session this run appends to; created fresh when not given.

        #305: a given id whose row is missing is recreated under the SAME id
        — the worker's auto-resume re-enters run() after attempt 1's husk
        cleanup deleted the brand-new empty session, and the resumed run must
        stay visible and writable under the id the UI already knows. A session
        always belongs to the project, also when it works in a copy (#504)."""
        project = project_root(workdir)
        if session_id is None:
            return self._db.create_session(project, title=prompt[:80]), True
        if self._db.session_workdir(session_id) is None:
            recreated = self._db.create_session(
                project, title=prompt[:80], session_id=session_id)
            return recreated, True
        return session_id, False

    def _boot_project(self, workdir: Path) -> dict:
        """Project scaffold + codegraph boot; returns the CODEGRAPH_BOOT event.

        Emitted after USER_PROMPT in _prepare_history: the trace contract
        keeps USER_PROMPT as the first event of a run (test_evals relies on
        it), so the event is built here but traced later.

        #301: this runs in a worker thread, concurrently with the previous
        turn's post-run tail, so it reads nothing that tail may be writing —
        the onboarding flag is attached afterwards, on the loop
        (`_attach_onboarding`), for exactly that reason.

        Best-effort to the last statement: it is awaited on the run's critical
        path, so an exception here would kill a run before its first request.
        `boot_codegraph` already converts CLI failures into a status, but the
        filesystem probes around it (`_has_healthy_index`, `index_is_stale`)
        can still raise `OSError`/`PermissionError` on an unreadable
        `.codegraph`, so the guard below is the belt to that braces — a review
        found the unguarded path, and the status is what reports it.
        """
        from .codegraph_boot import boot_codegraph
        from .scaffold import ensure_project_scaffold

        try:
            # A session's own copy (#504) has what the project committed; seed
            # files in it would only look like unsaved work.
            scaffold = (
                ensure_project_scaffold(workdir) if project_root(workdir) == workdir
                else {'created': [], 'errors': []})
            boot_status = boot_codegraph(workdir)
        except Exception as exc:  # noqa: BLE001 - boot must never kill a run
            logger.warning('project boot failed: %s: %s', type(exc).__name__, exc)
            return {
                'type': 'CODEGRAPH_BOOT',
                'status': 'failed',
                'reason': f'{type(exc).__name__}: {exc}',
            }
        boot_event: dict = {'type': 'CODEGRAPH_BOOT', 'status': boot_status['status']}
        if boot_status['reason']:
            boot_event['reason'] = boot_status['reason']
        if scaffold['created']:
            boot_event['scaffold_created'] = scaffold['created']
        if scaffold['errors']:
            logger.warning('project scaffold incomplete: %s', scaffold['errors'])
        return boot_event

    def _attach_onboarding(self, boot_event: dict, workdir: Path) -> dict:
        """Surface first-run project onboarding in the trace (#301).

        Runs on the event loop, after the drain, and NOT inside
        `_boot_project`: the previous turn's memory extraction writes the store
        this reads, so deciding "onboarding needed" inside the boot thread
        could answer against a store that is about to receive the answer. The
        overlap is meant to leave semantics alone, so the check stays ordered
        the way it was when boot was serial.

        Best-effort, like the boot it decorates: the store read behind
        `onboarding_needed` is a SQLite query, and this call sits ahead of the
        husk-cleanup `try` in `run`, so an escape here would kill a run before
        its first request AND leave an empty session row for #305 to resume
        into. The never-raises guarantee lives in the seam itself
        (`onboarding.onboarding_needed` catches the store error, warns, and
        answers False), so both call sites — this one and the pipeline's
        directive builder — are covered by one guard rather than two.
        """
        from .memory import MemoryStore
        from .onboarding import onboarding_needed

        if onboarding_needed(MemoryStore(self._db), workdir):
            boot_event['onboarding'] = True
        return boot_event

    def _session_role(self, session_id: str | None) -> str:
        """R114: the role this session runs under, always a registry name.

        The operator's per-session choice (sessions.role) when they made one,
        else `main`. A phase boundary still wins for its own run, because the
        plan step's tag is the more specific fact (`_detect_phase`).
        """
        from .functions import FUNCTIONS

        if session_id is None:
            return 'main'
        chosen = self._db.session_role(session_id)
        return chosen if chosen in FUNCTIONS else 'main'

    def _configured_thinking(self, session_id: str | None = None):
        """The thinking level the session's role runs at (None when unset, False
        when off).

        R114: thinking is per role. `main` is a registry role like any other
        (functions.py), so the session's own level comes from
        `[models.functions.<role>] thinking` through the same
        `resolve_function_config` every specialist uses — where the role is
        the session's (see `_session_role`). A phase boundary overrides it
        for that run (`PhaseTransition.thinking`), resolved in
        `_detect_phase` from the target role.
        """
        from .functions import resolve_function_config

        resolved = resolve_function_config(
            self._config, self._session_role(session_id))
        if resolved is None:  # pragma: no cover - the name is a registry key
            return None
        return parse_thinking(resolved[1])

    async def _prepare_history(
        self,
        session_id: str,
        prompt: str,
        model: Model | str | None,
        image_path: Path | None,
        vision_model: Model | None,
        traced: Callable[[dict], None],
        boot_event: dict,
        phase: PhaseTransition | None = None,
    ) -> PreparedRun:
        """Resolve the model, load/compact history, record context usage.

        DE-7b (#299): on a phase transition the model comes from the
        function profile and the session's message store is wiped — the
        session row keeps its identity (claims-store join, UI continuity);
        the model's context is what resets.
        """
        thinking = (
            phase.thinking if phase is not None and phase.thinking is not None
            else self._configured_thinking(session_id)
        )
        if phase is not None:
            resolved = phase.model if phase.model is not None else (
                self._resolve_run_model(model, image_path, vision_model))
            model_name = operator_model_name(resolved)
            traced({'type': 'USER_PROMPT', 'text': prompt})
            traced(boot_event)
            traced({'type': 'PHASE_START', 'function': phase.function})
            self._db.replace_messages(session_id, [])
            self._db.set_session_phase(session_id, phase.function)
            history: list = []
            cm = self._history.context_manager(
                model_name, chain=failover_names(resolved),
                thinking_on=will_think(resolved, thinking),
            )
            ctx_stats = cm.usage(history)
            traced({
                'type': 'CONTEXT_USAGE',
                'total_tokens': ctx_stats.total_tokens,
                'model_limit': ctx_stats.model_limit,
                'usage_percent': round(ctx_stats.usage_percent, 4),
            })
            self._db.update_session_context(
                session_id, ctx_stats.total_tokens, ctx_stats.model_limit
            )
            return PreparedRun(
                resolved=resolved, model_name=model_name, history=history,
                cm=cm,
            )
        resolved = self._resolve_run_model(
            model, image_path, vision_model, role=self._session_role(session_id))
        # #462: the window belongs to the model that answers first, not to a
        # failover wrapper's composite name (see operator_model_name).
        model_name = operator_model_name(resolved)

        history = self._history.load(session_id)
        traced({'type': 'USER_PROMPT', 'text': prompt})
        traced(boot_event)
        cm = self._history.context_manager(
            model_name, chain=failover_names(resolved),
            thinking_on=will_think(resolved, thinking),
        )
        # R106 #462: the summarising compaction moved into _assemble_agent.
        # Its budget is "what is left of the window", and what is left is not
        # known until the instructions and tool schemas of THIS request are
        # charged — measuring a history against the whole window here let a
        # 40,960-token window ship ~33k of tool schemas plus the conversation.
        ctx_stats = cm.usage(history)
        traced({
            'type': 'CONTEXT_USAGE',
            'total_tokens': ctx_stats.total_tokens,
            'model_limit': ctx_stats.model_limit,
            'usage_percent': round(ctx_stats.usage_percent, 4),
        })
        self._db.update_session_context(
            session_id, ctx_stats.total_tokens, ctx_stats.model_limit
        )
        return PreparedRun(
            resolved=resolved, model_name=model_name, history=history, cm=cm,
        )

    async def _assemble_agent(
        self,
        session_id: str,
        workdir: Path,
        prompt: str,
        prepared: PreparedRun,
        boot_event: dict,
        *,
        image_path: Path | None,
        approvals,
        subagent_model: Model | None,
        vision_model: Model | None,
        fix_loop: bool,
        test_command: str,
        on_edit: Callable[[dict], None],
        capture: Callable[[Path], None],
        traced: Callable[[dict], None],
        lane=None,
        phase: PhaseTransition | None = None,
        spend_ledger=None,
        run_id: str | None = None,
        on_event: Callable[[object], None] | None = None,
    ) -> AgentSpec:
        """Toolsets + instructions + the Agent, and the prompt to feed it."""
        thinking = (
            phase.thinking if phase is not None and phase.thinking is not None
            else self._configured_thinking(session_id)
        )

        # Pattern Approvals are session-scoped: load what past runs saved.
        if approvals is not None:
            approvals.patterns.update(self._db.session_patterns(session_id))
            if fix_loop:
                approvals.patterns.add(test_command.strip())
            approvals.on_pattern = (
                lambda pattern: self._db.record_pattern_approval(session_id, pattern)
            )

        project_shell = shell_bin_for(self._config, workdir)
        subagent = subagent_model or self._build_subagent_model()

        from .plugins import PluginContext, build_all

        plugin_ctx = PluginContext(
            workdir=workdir,
            config=self._config,
            db=self._db,
            session_id=session_id,
            home=self._config_home(),
            shell_bin=project_shell,
            test_command=test_command,
            fix_loop=fix_loop,
            approvals=approvals,
            subagent_model=subagent,
            thinking=thinking,
            review_model=self._build_review_model(),
            vision_model=vision_model,
            embedder=self.embedder,
            on_edit=on_edit,
            capture=capture,
            emitter=traced,
            lane=lane,
            main_model=prepared.resolved,
            model_resolver=self.function_model,
            spend_ledger=spend_ledger,
            run_id=run_id,
        )
        toolsets = await build_all(plugin_ctx)
        # Surface dead MCP servers to the agent: a mandated-but-unavailable
        # capability (e.g. 'always use codegraph') must be visible, not a
        # silent degradation (startup-contract defect, other-system report).
        from .plugins import mcp_status_block

        mcp_block = mcp_status_block(plugin_ctx.mcp_health)
        # R25: tool runtime errors feed back to the model as retries
        # instead of killing the run (3 strikes in PromptAssembler.agent).
        from .tool_errors import error_feedback_toolset

        toolsets = [error_feedback_toolset(toolsets)]
        # R80-3 #295 (DE-5): operator kill-switch + steer files, checked at
        # the dispatch boundary. Applied OUTSIDE error feedback so
        # OperatorHalt escapes unconverted and aborts the run.
        from .operator_files import operator_files_toolset

        toolsets = [operator_files_toolset(toolsets, workdir)]
        # #496: edits are collected into a group; the covering tests for the
        # group run when the agent moves on from editing, or when the run
        # ends (`flush_covering` in `_finalize_run`). Unchanged code is not
        # tested again. The budget is a setting (#496).
        toolsets = [covering_toolset(
            toolsets, workdir,
            budget_seconds=self._config.covering.budget_seconds)]
        # #502: an identical read-only call in the same response runs once -
        # one turn emitted 1485 identical read_file calls in three seconds.
        from .read_dedup import read_dedup_toolset

        toolsets = [read_dedup_toolset(toolsets)]

        from .memory import MemoryStore
        from .skills import SkillRegistry

        registry = SkillRegistry(self._config_home())
        store = MemoryStore(self._db)
        instructions = self._prompts.instructions(
            self._services, workdir, prompt, registry, store, self.embedder
        )
        if mcp_block:
            instructions += '\n\n' + mcp_block
        from .session_copies import copy_note

        own_copy = copy_note(workdir)
        if own_copy:
            instructions += '\n\n' + own_copy
        from .codegraph_boot import boot_hint

        hint = boot_hint(
            {'status': boot_event['status'], 'reason': boot_event.get('reason')}
        )
        if hint:
            instructions += '\n\n' + hint
        if lane is not None:
            # #297 DE-3: the agent must know where its shell commands run —
            # container (branch/mount) or honestly-degraded host tier.
            instructions += '\n\n' + lane.instructions_block()
        if phase is not None and phase.overlay:
            # DE-7b: the phase's registry overlay — persona/checklist
            # material for the function now staffing the session.
            instructions += '\n\n' + phase.overlay

        # R106 #460/#462: the window is shared. These instructions AND every
        # tool schema ride each request and no message accounts for them, so
        # charge both against the budget before the guard is built —
        # otherwise compaction measures history against a window it shares
        # with the prompt (a 40,527-token request died on a 24,576 window with
        # the guard silent: history alone was under compact_at). #462 measured
        # the second half: a five-word prompt with 3,586 tokens of history
        # went out as 45,291 on a 40,960 window, ~31.8k of it tool schemas the
        # reserve never charged.
        from .tooloverhead import tool_schema_tokens

        tool_cost = await tool_schema_tokens(
            toolsets, prepared.resolved, prepared.cm,
        )
        for name, error in tool_cost.failures:
            logger.warning(
                'tool schemas of %s are missing from the context reserve: %s',
                name, error,
            )
        instructions_tokens = prepared.cm.estimate_tokens(instructions)
        overhead = instructions_tokens + tool_cost.tokens
        budget = prepared.cm.reserve(overhead)
        traced({
            'type': 'CONTEXT_RESERVED',
            'overhead_tokens': overhead,
            'instructions_tokens': instructions_tokens,
            'tool_tokens': tool_cost.tokens,
            'tool_count': tool_cost.tool_count,
            # #464: present only when schemas are held back, so a trace shows
            # why the reserve is smaller than the tool surface suggests.
            **(
                {'deferred_tool_count': tool_cost.deferred_count}
                if tool_cost.deferred_count else {}
            ),
            'window': prepared.cm.model_limit,
            'history_budget': budget,
            # #467: present only for a failover chain; the budget above is its
            # smallest window, so the number the run compacted against is
            # explainable from the trace alone.
            **(
                {'failover_windows': [list(w) for w in prepared.cm.windows]}
                if len(prepared.cm.windows) > 1 else {}
            ),
        })
        if prepared.cm.cannot_fit_any_history:
            # #462: refuse rather than send what the provider must reject. The
            # fixed cost alone fills the window, so there is no history size
            # that fits; a provider 400 with a raw payload tells the operator
            # far less than this.
            from .errors import ContextWindowExceeded

            raise ContextWindowExceeded(
                instructions_tokens=instructions_tokens,
                tool_tokens=tool_cost.tokens,
                tool_count=tool_cost.tool_count,
                model_limit=prepared.cm.model_limit,
                model_name=prepared.model_name,
            )

        # R106 #462: now that the fixed cost is charged, summarise what no
        # longer fits. Before this move the history was measured against the
        # whole window, so a 40,960-token model would keep ~32k of history
        # alongside ~33k of tool schemas and die at the provider instead of
        # compacting. `maybe_compact` returns the history unchanged when it
        # fits, so this is a no-op on the common run.
        prepared.history, compacted = await self._history.maybe_compact(
            prepared.history, prepared.resolved, on_event, session_id,
            cm=prepared.cm, traced=traced,
        )
        if compacted:
            self._history.persist(session_id, prepared.history)
        ctx_stats = prepared.cm.usage(prepared.history)
        traced({
            'type': 'CONTEXT_USAGE',
            'total_tokens': ctx_stats.total_tokens,
            'model_limit': ctx_stats.model_limit,
            'usage_percent': round(ctx_stats.usage_percent, 4),
            'reserved_tokens': ctx_stats.reserved_tokens,
        })

        caps = context_capabilities(
            prepared.cm, traced,
            per_request=self._config.models.compact_per_request,
            models=self._config.models,
        )
        settings = self._prompts.model_settings(
            self._services, prepared.resolved, thinking)
        agent = self._prompts.agent(
            prepared.resolved, instructions, toolsets, settings,
            capabilities=caps, name='main',
        )

        # R71 #263: a session's first turn rides the executed kickoff —
        # takeover orientation, or the greenfield interview — composed
        # ahead of build_run_prompt so image attachment is unaffected.
        # Later turns run the user's words alone. DE-7b: a phase
        # transition also starts from empty history, but the handoff
        # artifact IS the orientation — the kickoff must not re-fire.
        if not prepared.history and phase is None:
            from .kickoff import (
                _headered,
                compose_first_prompt,
                interrupted_claims_block,
                kickoff_block,
                leftover_copies_block,
            )

            mode, kick = kickoff_block(workdir)
            # DE-4 #294: dead-session claims in this workdir ride the first
            # turn too, so the replacement session can resume instead of
            # re-deriving. Empty when nothing is interruptible.
            from .execution import ExecutionStore
            from .worktrees import leftover_worktrees

            claims = ExecutionStore(self._db, str(workdir)).interrupted()
            if claims:
                block = interrupted_claims_block(claims)
                kick = f'{kick}\n\n{block}' if kick else _headered(block)
            # #506: a copy a crash left behind is listed at the next start,
            # removable in one call (`worktree_remove`).
            copies = leftover_worktrees(workdir)
            if copies:
                block = leftover_copies_block(copies)
                kick = f'{kick}\n\n{block}' if kick else _headered(block)
            if kick:
                prompt = compose_first_prompt(prompt, kick)
                traced({'type': 'KICKOFF', 'mode': mode})
        if phase is not None and phase.handoff:
            # DE-7b: the get-up-to-speed artifact rides ahead of the user's
            # words — the model sees exactly what it needs, history-faithful
            # (this composed turn is what gets persisted).
            prompt = f'{phase.handoff}\n\n---\n\n{prompt}'
        run_prompt = build_run_prompt(prompt, image_path)  # #82: image → BinaryContent
        if image_path is not None:
            traced({'type': 'IMAGE_ATTACHED', 'path': str(image_path)})
        return AgentSpec(
            agent=agent, run_prompt=run_prompt, instructions=instructions,
            toolsets=toolsets, history=prepared.history, capabilities=caps,
            settings=settings,
        )

    async def _finalize_run(
        self,
        session_id: str,
        workdir: Path,
        result,
        prepared: PreparedRun,
        agent_spec: AgentSpec,
        *,
        approvals,
        fix_loop: bool,
        test_command: str,
        max_test_iterations: int,
        emit,
        traced,
        started,
        lane=None,
        diff_before: str,
        tree_before: str | None = None,
        load_before: frozenset[str] | None = None,
        run_touched: list | None = None,
        spend_ledger=None,
        covering_report: CoverReport | None = None,
        covering_usages: tuple = (),
    ) -> RunOutcome:
        """Persist, run the fix loop if asked, record usage, spawn the tail.

        #310: `diff_before` + `run_touched` carry the run-scoped gate
        signals; `run_changed` is evaluated HERE — after the fix loop — so
        fix-loop-only edits arm the audit like any other change (the
        release evaluator caught the pre-fix-loop evaluation as a
        misgating edge)."""
        self._history.persist(session_id, result.all_messages())
        # Prefer the provider's own token count for the final request (it
        # includes instructions + history); fall back to the estimate.
        self._history.persist_actual_context(session_id, result, prepared.cm)

        # Fix-until-green loop: run the tests, feed failures back, repeat.
        usages = [result.usage, *covering_usages]
        if fix_loop and approvals is not None:
            shell_bin = shell_bin_for(self._config, workdir)
            result, retry_usages = await self._run_fix_loop(
                session_id, prepared.resolved, agent_spec.instructions,
                agent_spec.toolsets, agent_spec.history, result, workdir,
                test_command, shell_bin, max_test_iterations, emit, lane=lane,
                capabilities=agent_spec.capabilities,
                settings=agent_spec.settings,
            )
            # #81: the loop returns every request's usage (main + retries);
            # bill the whole sequence exactly once below.
            usages = retry_usages

        # A long run's work is on its own branch, so this tree is not it.
        load_problems: list[str] = []
        if lane is None:
            result, repair_usages, load_problems = await self._repair_load(
                session_id, prepared, agent_spec, result, workdir, load_before,
                traced)
            usages = [*usages, *repair_usages]

        # #496: a run that ends on an edit is still checked - whatever the
        # edits left pending run now, before the run counts as done. A lane
        # routes its edits through the sandbox, so it usually has nothing
        # pending; flushing anyway costs a dict lookup. The report `run`
        # already fed back to the agent (#502) is the one this run reports.
        if covering_report is None:
            covering_report = await flush_covering(agent_spec.toolsets)

        from .telemetry import sum_usages

        # R93-A: the run's usage contains every delegation's spend (they share
        # the accumulator); the delegations already wrote their own usage rows.
        # Charge this row the remainder so `session_usage` sums disjoint slices
        # instead of double-counting delegated spend against the Budget Cap.
        run_usage = sum_usages(usages)
        if spend_ledger is not None:
            run_usage = spend_ledger.net(run_usage)

        self._post.record_run_usage(
            session_id, prepared.model_name, run_usage, started, traced
        )
        self._services.check_budget(session_id)
        # #310: the gate signals are evaluated here — AFTER the fix loop —
        # so fix-loop-only edits arm the audit like any other change. The
        # fingerprint runs in a thread: a wedged git must stall a worker
        # thread, not the event loop (review finding on b3817ad).
        diff_after = await asyncio.to_thread(self._diff_fingerprint, workdir)
        run_changed = bool(run_touched) or diff_after != diff_before
        tree_after = await asyncio.to_thread(tree_state, workdir)
        files_changed = None
        if lane is None and tree_before and tree_after:
            files_changed = bool(run_touched) or tree_after != tree_before
        # Post-run passes (extraction + claims audit) run in the background:
        # RUN_FINISHED must not wait ~90s on them (user friction). The next
        # turn drains them before its prompt is assembled, so extraction
        # still lands before it can matter (see _drain_pending_post_run).
        self._pending_post_run[session_id] = asyncio.create_task(
            self._post_run_tail(session_id, result, workdir, approvals, traced,
                                prepared.resolved, agent_spec,
                                run_changed=run_changed)
        )
        return RunOutcome(
            session_id=session_id,
            output=result.output,
            model_name=prepared.model_name,
            lane_note=lane.summary_note() if lane is not None else None,
            files_changed=files_changed,
            load_problems=tuple(load_problems),
            covering=covering_report,
        )

    async def _post_run_tail(self, session_id: str, result, workdir, approvals,
                             traced, resolved, agent_spec: AgentSpec,
                             *, run_changed: bool) -> None:
        """Extraction + claims audit, concurrent, best-effort — never fails a run.

        #310: the audit is gated on the RUN's changes (edit-tool events or a
        moved diff fingerprint), not on the workdir being dirty — a standing
        dirty file no longer fires the audit every turn. #309: every event
        the tail emits carries phase='post-run' and the tail brackets itself
        with POST_RUN_BEGIN / POST_RUN_END, so post-RUN_FINISHED activity
        (including the retry agent's raw tool events between the markers)
        can never read as live run activity in the trace."""
        def post_traced(event: dict) -> None:
            traced({**event, 'phase': 'post-run'})

        try:
            post_traced({'type': 'POST_RUN_BEGIN'})
            # #24: extraction and the claims audit are independent — run them
            # concurrently so the tail costs max(), not sum().
            if run_changed:
                await asyncio.gather(
                    self._post.extract_memory(session_id, workdir, emit=post_traced),
                    self._post.verify_claims(
                        session_id, result, workdir, approvals, post_traced,
                        resolved=resolved, history=agent_spec.history,
                        instructions=agent_spec.instructions,
                    ),
                )
            else:
                post_traced({'type': 'CLAIMS_SKIPPED', 'reason': 'no_run_changes'})
                await self._post.extract_memory(session_id, workdir, emit=post_traced)
        except Exception:  # noqa: BLE001 — background tail must never crash the engine
            logging.getLogger(__name__).warning(
                'post-run passes failed for session %s', session_id, exc_info=True
            )
        finally:
            # POST_RUN_END in finally: the bracket closes even when the drain
            # bound cancels the tail mid-flight (#308/#309).
            post_traced({'type': 'POST_RUN_END'})
            self._pending_post_run.pop(session_id, None)

    async def drain_post_run(self, timeout: float = _POST_RUN_DRAIN_TIMEOUT_S) -> None:
        """Await all pending post-run tails (used before the next turn and on
        shutdown/tests so extraction always lands)."""
        tasks = [t for t in self._pending_post_run.values() if not t.done()]
        if not tasks:
            return
        try:
            await asyncio.wait_for(asyncio.wait(tasks), timeout=timeout)
        except TimeoutError:
            logging.getLogger(__name__).warning(
                'post-run passes still pending after %ss; cancelling them', timeout
            )
            await self._cancel_post_run_tasks(tasks)

    async def _cancel_post_run_tasks(self, tasks: list) -> None:
        """Cancel tails past the drain bound and LET THEIR CLEANUP RUN (#308).

        `wait_for(asyncio.wait(tasks))` on timeout abandons the tasks —
        asyncio.wait() does not cancel pending tasks — so a tail cut at the
        bound died with process exit mid-flight and its cancellation handler
        never ran (the claims verdict of run mY5V_HxeMdk was lost exactly
        this way). Cancelling and awaiting lets `except CancelledError`
        handlers emit their terminal events; the grace bound keeps a handler
        that ignores cancellation from wedging shutdown."""
        for t in tasks:
            t.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=_POST_RUN_CANCEL_GRACE_S,
            )
        except TimeoutError:
            logging.getLogger(__name__).warning(
                'post-run tail ignored cancellation for %ss; abandoning',
                _POST_RUN_CANCEL_GRACE_S,
            )

    async def _drain_pending_post_run(self) -> None:
        """Called at the start of every run: wait out the previous turn's
        post-run passes so memory extraction lands before this prompt is
        assembled. Bounded — a stuck tail delays but never blocks."""
        await self.drain_post_run()

    def _trim_after_overflow(self, session_id: str, prepared: PreparedRun,
                             exc: Exception, traced) -> list | None:
        """Reclaim context after a request the window could not answer (#466).

        Returns the trimmed history (already persisted) or None when nothing
        could be reclaimed — the caller then re-raises, because a request the
        provider has already refused unchanged cannot succeed.

        TWO ways a window runs out, and they are planned differently:

        - *The provider refused the prompt* (`context_overflow_from`): it
          reports the two numbers that make a trim target computable. The
          target uses the provider's own report, not our estimate. The guard
          compacts against `cm.usage()`, and this path exists precisely
          because that estimate came out low, so "it fits now" is not evidence:
          the observed overflow said `prompt (153021 tokens)` for a history
          the estimator put far below that. `bias = reported / estimated`
          turns the reported prompt back into estimator units, so the budget
          the mechanical pass keeps is the one the provider will accept.

          The WINDOW is the provider's too, and it is the smaller of the two
          (#466 measured): a run whose `context_limits` entry claimed 350,000
          trimmed toward 0.7 x 350,000 while the server refused at 131,072, so
          the "trim" fit nothing and the history came back untouched — the
          refusal stood with the retry unable to help. Whatever we believe,
          the provider has just said no at ITS number; planning against the
          smaller window is the only target that is true for both. The bias is
          allowed below 1 for the same reason (measured estimator 174,138
          against a reported 153,021 — overcounting is as real as
          undercounting), within a band wide enough to absorb a misparse and
          narrow enough to stay useful (`_OVERFLOW_BIAS_MIN`/`_MAX`).

        - *The model spent the answer room and said nothing*
          (`output_token_limit_from`, R111): the request fitted, and the model
          burned the whole `max_tokens` before a usable part — on a thinking
          model, on thinking alone. Measured on run 2bec7ce1fab441fb: `Model
          token limit (25100) exceeded before any response was generated`,
          where 25,100 was our own clamped room, so the history was leaving the
          model 25,100 tokens to think in. There is no provider report to plan
          from, and there is nothing the answer could have been trimmed into —
          the history is what must give. The target is the same one the guard
          aims at (`cm.history_target`, which reserves the model's own
          completion allowance), so `mechanical_compact`'s ladder escalates
          until the history really fits under it. The history is RELOADED from
          the session store, not taken from the request: the per-request guard
          is request-scoped, so what the provider saw was trimmed and what is
          persisted is not — the persisted history is the one with room to
          reclaim.
        """
        from .context import OVERFLOW_TARGET_FRACTION, mechanical_compact
        from .errors import context_overflow_from, output_token_limit_from

        overflow = context_overflow_from(exc)
        starved = overflow is None and output_token_limit_from(exc)
        if overflow is None and not starved:
            return None
        cm = prepared.cm
        history = self._history.load(session_id)
        estimated_before = cm.usage(history).total_tokens or 1
        if overflow is None:
            # No provider numbers: aim at the guard's own target, which already
            # reserves this model's completion allowance, and let the mechanical
            # ladder escalate until the history is under it.
            fraction = min(
                1.0, max(0.05, cm.history_target / max(1, cm.available)),
            )
            # A thinking run is retried with thinking off (`_run_agent`), which
            # is a different request whatever the history weighs. So a history
            # that already fits is left whole: trimming it cannot help. Measured
            # 2026-12-26: cut to 39,593 real tokens, the retry looped again and
            # spent 49,256.
            thinking = cm.answer_floor is not None
            trimmed, cleared = history, 0
            if not thinking or estimated_before > cm.history_target:
                trimmed, cleared = mechanical_compact(
                    history, cm, keep_budget_fraction=fraction, force=True,
                )
            if not cleared and not thinking:
                return None
            if cleared:
                self._history.persist(session_id, trimmed)
            traced({
                'type': 'CONTEXT_RETRY',
                'reason': 'output token limit',
                **({'thinking': 'off'} if thinking else {}),
                'target_history': cm.history_target,
                'answer_floor': cm.completion_floor,
                'estimated_before': estimated_before,
                'keep_fraction': round(fraction, 3),
                'cleared_parts': cleared,
                'estimated_after': cm.usage(trimmed).total_tokens,
            })
            return trimmed
        # The provider counts the WHOLE request (fixed cost + history); our
        # estimate of the history alone. Subtract the fixed cost from both
        # sides so the ratio is a bias on the history, not a blend of the two —
        # blending would under-trim by exactly the reserved amount.
        window = cm.model_limit
        if overflow.window and overflow.window > 0:
            window = min(window, overflow.window)
        target_total = int(window * OVERFLOW_TARGET_FRACTION)
        target_history = max(1, target_total - cm.reserved)
        bias = 1.0
        if overflow.prompt_tokens:
            reported_history = overflow.prompt_tokens - cm.reserved
            bias = min(_OVERFLOW_BIAS_MAX, max(
                _OVERFLOW_BIAS_MIN, reported_history / estimated_before))
        fraction = min(1.0, max(0.05, (target_history / bias) / max(1, cm.available)))
        trimmed, cleared = mechanical_compact(
            history, cm, keep_budget_fraction=fraction, force=True,
        )
        if not cleared:
            return None
        self._history.persist(session_id, trimmed)
        traced({
            'type': 'CONTEXT_RETRY',
            'reason': 'provider overflow',
            'provider_prompt_tokens': overflow.prompt_tokens,
            'provider_window': overflow.window,
            'target_window': window,
            'estimated_before': estimated_before,
            'estimate_bias': round(bias, 2),
            'keep_fraction': round(fraction, 3),
            'cleared_parts': cleared,
            'estimated_after': cm.usage(trimmed).total_tokens,
        })
        return trimmed

    async def _run_agent(self, agent, prompt, history, model_name, traced, cp_holder,
                         persist=None, stream: bool = True, usage_limits=None,
                         cm=None, on_overflow=None, inbox=None):
        """Drive one agent run; stream AG-UI deltas only when `stream` is set.

        History is snapshotted after every tool turn (self-review H7), so a
        crash or stop never loses the in-flight exchange — for headless runs
        too. When streaming, deltas go to the UI via `traced`. When NOT
        streaming (headless) we deliberately skip `node.stream()` so
        pydantic-ai executes the model on its non-streaming path and reports
        exact usage — keeping the Budget Cap correct. `traced` is a no-op
        when no emitter is attached.

        #466: a provider that rejects the request as too large gets exactly
        one retry with a mechanically trimmed history (`on_overflow` returns
        it, or None when nothing could be reclaimed — then the error stands).
        The retry is deliberately not a loop: a second identical rejection
        means the trim cannot make it fit, and repeating it would spend money
        on a request the provider has already refused.

        An answer that was only repeating itself gets the same one retry, from
        the request it was answering (`repetition.RepetitionWatch`, R111).
        """
        if stream:
            traced({'type': 'RUN_STARTED'})
        # One accumulator across both attempts (`agent.iter(usage=...)` fills
        # the object it is given, and the result carries it). A mid-run overflow
        # has already spent requests, so the retry adds to those totals instead
        # of replacing them — otherwise the refused attempt is free in the
        # budget and the per-run ceiling is applied twice.
        from pydantic_ai import capture_run_messages
        from pydantic_ai.usage import RunUsage

        from .child_run import unanswered
        from .repetition import RepeatedAnswer

        usage = RunUsage()
        thinking = cm is not None and cm.answer_floor is not None
        try:
            with capture_run_messages() as messages:
                return await self._drive_agent(
                    agent, prompt, history or None, traced, cp_holder,
                    persist=persist, stream=stream, usage_limits=usage_limits,
                    usage=usage, inbox=inbox,
                )
        except Exception as exc:
            repeated = isinstance(exc, RepeatedAnswer)
            if repeated:
                # Not the persisted history: that one lacks the results of the
                # last tools, and they would run a second time.
                trimmed = unanswered(messages)
                traced({'type': 'CONTEXT_RETRY', 'reason': str(exc),
                        **({'thinking': 'off'} if thinking else {})})
            elif on_overflow is None:
                raise
            else:
                trimmed = on_overflow(exc)
            if trimmed is None:
                raise
            if stream:
                # The overflowing attempt may have opened a text message; close
                # it so the retry's deltas do not append to a dead one.
                traced({'type': 'TEXT_MESSAGE_END'})
            from .errors import output_token_limit_from

            # The model thought until its allowance was gone. Asked the same way
            # it does so again, so the rest of this run goes without thinking;
            # the next run is back on the configured level.
            runaway = thinking and (repeated or output_token_limit_from(exc))
            return await self._drive_agent(
                agent,
                # A mid-run history already ends with the unanswered request.
                None if _ends_with_pending_request(trimmed) else prompt,
                trimmed or None, traced, cp_holder,
                persist=persist, stream=stream, usage_limits=usage_limits,
                usage=usage, inbox=inbox,
                model_settings={'thinking': False} if runaway else None,
            )

    async def _covering_feedback(
        self, result, agent_spec: AgentSpec, session_id: str,
        prepared: PreparedRun, traced, *, emit=None, cp_holder=None, inbox=None,
    ):
        """The covering check's report, given to the agent before its answer
        stands (#496, #502).

        The check used to be flushed only in `_finalize_run`, after the model
        had already said it was done and nobody read the report - a red
        covering test was a surprise at the push gate instead of a finding in
        the agent's own next turn. Any pending group is flushed here; a failing
        report is fed back for up to MAX_COVERING_ROUNDS, and the last report
        is the one the outcome carries.
        """
        report = await flush_covering(agent_spec.toolsets)
        usages: list = []
        for _ in range(MAX_COVERING_ROUNDS):
            if report is None or report.reason != 'failed':
                break
            feedback = (
                'The covering tests for the files you changed failed. Fix them '
                'before you report the work as done - this is the end-of-run '
                'check:\n\n' + report.render()
            )
            result = await self._run_agent(
                agent_spec.agent, feedback, result.all_messages(),
                prepared.model_name, traced,
                cp_holder=cp_holder,
                persist=lambda msgs: self._history.persist(session_id, msgs),
                stream=emit is not None,
                usage_limits=self._services.usage_limits(),
                cm=prepared.cm,
                on_overflow=lambda exc: self._trim_after_overflow(
                    session_id, prepared, exc, traced,
                ),
                inbox=inbox,
            )
            usages.append(result.usage)
            again = await flush_covering(agent_spec.toolsets)
            if again is None:
                break  # nothing further was edited: the failing report stands
            report = again
        return result, usages, report

    async def _drive_agent(self, agent, prompt, history, traced, cp_holder, *,
                           persist=None, stream: bool = True, usage_limits=None,
                           usage=None, model_settings=None, inbox=None):
        """One pass of the agent loop; `_run_agent` owns retry and events."""
        inbox = inbox if inbox is not None else Inbox()
        try:
            return await self._drive_with_inbox(
                agent, prompt, history, traced, inbox, persist=persist,
                stream=stream, usage_limits=usage_limits, usage=usage,
                model_settings=model_settings)
        finally:
            inbox.detach()

    async def _drive_with_inbox(self, agent, prompt, history, traced, inbox, *,
                                persist, stream, usage_limits, usage, model_settings):
        from pydantic_ai.messages import (
            FunctionToolCallEvent,
            FunctionToolResultEvent,
            PartDeltaEvent,
            PartStartEvent,
            TextPart,
            TextPartDelta,
        )

        from .repetition import RepetitionWatch, thinking_limit

        emit = traced
        async with agent.iter(prompt, message_history=history or None,
                              usage_limits=usage_limits, usage=usage,
                              model_settings=model_settings) as run:
            inbox.attach(run, history)
            async for node in run:
                if agent.is_model_request_node(node):
                    if not stream:
                        continue
                    emit({'type': 'TEXT_MESSAGE_START', 'role': 'assistant'})
                    watch = RepetitionWatch(
                        thinking_limit(self._config.models, run.ctx.deps.model))
                    async with node.stream(run.ctx) as node_stream:
                        async for event in node_stream:
                            inbox.tell_read(emit)
                            watch.see(event)
                            if isinstance(event, PartStartEvent) and isinstance(
                                event.part, TextPart
                            ):
                                emit({
                                    'type': 'TEXT_MESSAGE_CONTENT',
                                    'delta': event.part.content,
                                })
                            elif isinstance(event, PartDeltaEvent):
                                delta = event.delta
                                if isinstance(delta, TextPartDelta) and delta.content_delta:
                                    emit({
                                        'type': 'TEXT_MESSAGE_CONTENT',
                                        'delta': delta.content_delta,
                                    })
                                elif (
                                    hasattr(delta, 'args_delta')
                                    and delta.args_delta
                                ):
                                    emit({
                                        'type': 'TOOL_CALL_ARGS',
                                        'delta': delta.args_delta,
                                    })
                    emit({'type': 'TEXT_MESSAGE_END'})
                elif agent.is_call_tools_node(node):
                    # Persist incrementally so gates/stops/crashes keep history.
                    if persist is not None:
                        persist(run.all_messages())
                    inbox.settle(emit)
                    if not stream:
                        continue
                    async with node.stream(run.ctx) as node_stream:
                        async for event in node_stream:
                            if isinstance(event, FunctionToolCallEvent):
                                emit({
                                    'type': 'TOOL_CALL_START',
                                    'tool_name': event.part.tool_name,
                                    'args': event.part.args,
                                })
                            elif isinstance(event, FunctionToolResultEvent):
                                result_part = event.part
                                emit({
                                    'type': 'TOOL_CALL_END',
                                    'tool_name': result_part.tool_name,
                                    'result': str(result_part.content)[:2000],
                                })
            result = run.result
        # NB: terminal RUN_FINISHED is emitted by the worker after persistence.
        return result
