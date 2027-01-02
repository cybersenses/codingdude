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
"""R80-4 #296 (DE-2): the evaluator pass — a fresh-context grader.

One WorkEvaluator per run: it gathers the ticket contract, the attempt's
plan + step evidence, and the work diff, then hands all of it to a
read-only delegate session (Anthropic's fresh-context-evaluator primitive:
the session that did the work is the least able to judge it). The delegate
explores read-only and returns a structured verdict through its single
submit_verdict tool — no prose parsing. The verdict record is persisted on
the attempt by the caller (ExecutionStore.record_evaluation); NEEDS_WORK
findings ride the resume render into the next work prompt.

Model resolution (today): subagent → main; the DE-7 registry re-points it
to the evaluator function profile in #299. No model → callers skip with an
honest note; evaluation is never fabricated.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from .ast_tools import reading_tools
from .db import Database
from .errors import failure_text
from .execution import CONSOLIDATION_TRIGGER, NO_VERDICT, ExecutionStore, content_tree
from .project_key import project_key
from .tools import run_captured
from .worktrees import WorktreeError, branch_worktree, existing_worktree

if TYPE_CHECKING:
    from .consolidation import ConsolidationSummary

logger = logging.getLogger(__name__)

#: Bounded context: the diff the evaluator sees (chars).
_DIFF_CAP = 20_000


def resolve_evaluator_model(subagent_model, main_model):
    """The evaluator's model today: explicit subagent slot → main run model.
    Both None → the caller skips evaluation honestly (never fabricated)."""
    return subagent_model or main_model or None


def resolve_evaluator_from_config(config, model_resolver=None):
    """The evaluator's model from its DE-7a function profile (#298).

    When `[models.functions.evaluator]` sets an explicit model, resolve it
    through `model_resolver` (default: the engine's `_model_from_name`
    seam, lazy-imported — plugins must not import engine at module level)
    and return `(model, parsed_thinking)`; the profile thinking is resolved by
    `thinking_setting` like every other thinking setting. Without an
    explicit profile model, returns `(None, None)` and the caller falls
    back to the `resolve_evaluator_model` chain (subagent → main), which
    stays byte-compatible with pre-#298 behavior.

    A profile that sets only `thinking` runs on the helpers' model at that
    level. It used to be ignored, so the evaluator thought at whatever level
    the session was set to.
    """
    entry = config.models.functions.get('evaluator')
    if entry is None or not (entry.model or entry.thinking):
        return None, None

    def _default_resolver(name: str):
        from .engine import _model_from_name

        return _model_from_name(
            name, config.models.fallback_base_url, config.providers)

    try:
        model = (model_resolver or _default_resolver)(
            entry.model or config.models.subagent)
    except Exception:  # noqa: BLE001 — helpers without credentials
        if entry.model:
            raise
        return None, None
    from .capabilities import thinking_setting

    return model, thinking_setting(model, entry.thinking)


def _ticket_contract(db: Database, workdir: str, ticket_id: int) -> str:
    row = db._conn.execute(
        'SELECT title, body FROM tickets WHERE id = ? AND workdir = ?',
        (ticket_id, project_key(workdir)),
    ).fetchone()
    if row is None:
        return f'(ticket #{ticket_id} not found)'
    return f'ticket #{ticket_id}: {row["title"]}\n{row["body"] or ""}'


class WorkEvaluator:
    """Grades work against the ticket contract with a fresh read-only
    session; the verdict record is returned for the caller to persist."""

    def __init__(
        self, db: Database, workdir: Path, model,
        thinking=None, delegation_config=None, db_session: str = '',
        models=None,
    ) -> None:
        self.db = db
        self.workdir = Path(workdir)
        self.model = model
        self.thinking = thinking
        self.max_requests = getattr(delegation_config, 'max_requests', 12)
        self.db_session = db_session
        # R94-B #346: the configured ceilings, so a grading pass cannot spend
        # unbounded inside a run that has one.
        self.models = models
        # R91 #338: one-shot cache profile — every grading pass re-sends the
        # same long instructions over a different ticket/diff.
        from .agent_caps import ONE_SHOT, cache_capabilities

        self._cache_capabilities = cache_capabilities(models, ONE_SHOT)

    def _attempt_summary(self, store: ExecutionStore, attempt_id: int) -> str:
        attempt = store._by_id(attempt_id)
        if attempt is None:
            return '(no attempt record)'
        steps = attempt['steps_json']
        evidence_lines = []
        for i, step in enumerate(json_steps(steps)):
            status = step.get('status', 'todo')
            line = f'- step {i} [{status}] {step.get("text", "")}'
            ev = step.get('evidence')
            if ev:
                line += f' — evidence: {ev}'
            evidence_lines.append(line)
        return '\n'.join(evidence_lines) or '(no steps recorded)'

    async def _work_diff(self, base: str | None = None, path: str | None = None) -> str:
        """The work the evaluator grades: everything since `base`, the commit
        the attempt started from, so committed work is still there to grade.
        Without one, or when it is gone, what is not committed. Untracked files
        come with bounded contents: a diff alone hides them.
        Strictly read-only: no `git add -N` index mutation.
        `path` grades the given tree; without one, the evaluator's own workdir.
        """
        graded = Path(path) if path else self.workdir
        parts: list[str] = []
        cap = await run_captured(
            ['git', 'diff', '--stat', '--patch', base or 'HEAD'],
            cwd=graded, timeout=60)
        if base and cap is not None and cap.code != 0:
            return await self._work_diff(path=str(graded))
        if cap is None:
            parts.append('(diff unavailable — timed out)')
        elif cap.code != 0:
            # not a git repo (or broken): say so, never feed raw stderr
            # to the grader as if it were a diff
            parts.append('(no git diff available — grade from repo reads)')
        elif cap.combined.strip():
            parts.append(cap.combined[:12_000])
            if len(cap.combined) > 12_000:
                parts.append(f'(cut at 12000 of {len(cap.combined)} characters: '
                             'read the files for the rest)')
        status = await run_captured(
            ['git', 'ls-files', '--others', '--exclude-standard'],
            cwd=graded, timeout=30)
        untracked = (
            [ln for ln in (status.stdout or '').splitlines() if ln.strip()]
            if status is not None and status.code == 0 else []
        )
        if untracked:
            parts.append(
                'untracked files (new work): ' + ', '.join(untracked[:50]))
            shown = 0
            for name in untracked:
                if shown >= 5:
                    parts.append(f'(… {len(untracked) - 5} more untracked)')
                    break
                target = graded / name
                try:
                    text = target.read_text(encoding='utf-8', errors='replace')
                except OSError:
                    continue
                parts.append(f'--- {name} (untracked, first 4000 chars)\n'
                             f'{text[:4000]}')
                shown += 1
        return '\n'.join(parts)[:_DIFF_CAP] if parts else '(empty diff)'

    def _bill(self, usage) -> None:
        if not self.db_session:
            return
        try:
            cost = getattr(usage, 'cost', None)
            self.db.record_usage(
                self.db_session,
                model=str(getattr(self.model, 'model_name', self.model)),
                requests=getattr(usage, 'requests', 0) or 0,
                input_tokens=getattr(usage, 'input_tokens', 0) or 0,
                output_tokens=getattr(usage, 'output_tokens', 0) or 0,
                cost_usd=float(cost) if cost is not None else None,
                # M6 (#298): evaluator spend is tagged to its function so
                # cost attribution per function works.
                function_name='evaluator',
            )
        except Exception:  # noqa: BLE001 — accounting must never fail grading
            logger.warning('evaluator usage billing failed', exc_info=True)

    def _resolve_copy(self, copy: str) -> Path:
        """The tree a `copy` points at: an existing worktree path (absolute or
        under `.codingdude-worktrees/`), or a branch name resolved through
        `worktrees.branch_worktree`. An unknown copy raises a readable error."""
        if Path(copy).is_absolute():
            return existing_worktree(self.workdir, copy)
        try:
            return branch_worktree(self.workdir, copy)
        except WorktreeError:
            pass
        try:
            return existing_worktree(self.workdir, copy)
        except WorktreeError as exc:
            raise WorktreeError(
                f'unknown copy: {copy!r} — not an existing worktree path or branch'
            ) from exc

    async def evaluate(
        self, ticket_id: int, attempt_id: int, trigger: str,
        step_index: int | None = None, copy: str = '',
    ) -> dict:
        """One grading pass; returns the verdict record (the caller
        persists it via ExecutionStore.record_evaluation).
        `copy` grades a different worktree: the graded tree is that copy's
        path, named in the record and the prompt."""
        from .prompts import load_prompt

        graded = self._resolve_copy(copy) if copy else self.workdir
        graded_str = str(graded)
        sha = ''
        cap = await run_captured(
            ['git', 'rev-parse', '--verify', 'HEAD'],
            cwd=graded, timeout=30)
        if cap is not None and cap.code == 0:
            sha = cap.stdout.strip()
        store = ExecutionStore(self.db, str(self.workdir))
        attempt = store._by_id(attempt_id) or {}
        # The files as graded: taken first, so an edit during a slow pass
        # makes its PASS stale instead of slipping in under it.
        tree = await asyncio.to_thread(content_tree, graded_str)
        diff = await self._work_diff(attempt.get('base_sha'), graded_str)
        # Wrong-tree refusal, before any model spend: a git graded tree with
        # no diff and no untracked files is not gradeable.
        if sha and diff == '(empty diff)':
            record: dict = {
                'trigger': trigger,
                'step_index': step_index,
                'verdict': NO_VERDICT,
                'findings': [],
                'summary': f'wrong tree / not gradeable: no diff in {graded_str} at commit {sha}',
                'graded_workdir': graded_str,
                'graded_commit': sha,
                'tree': tree,
            }
            store.record_evaluation(attempt_id, record)
            logger.info(
                'EVALUATION ticket=%s attempt=%s verdict=%s findings=%d',
                ticket_id, attempt_id, record['verdict'], 0,
            )
            return record
        # The rubric lives in the agent instructions; the prompt carries the
        # graded artifacts (contract, evidence, diff) — stated once each.
        tree_section = (
            f'## Tree graded\n{graded_str} at commit {sha}\n\n'
            if sha else f'## Tree graded\n{graded_str} (not a git repo)\n\n'
        )
        prompt = (
            tree_section +
            '## Ticket contract\n'
            f'{_ticket_contract(self.db, str(self.workdir), ticket_id)}\n\n'
            '## Claimed plan and step evidence\n'
            f'{self._attempt_summary(store, attempt_id)}\n\n'
            f'## Work diff\n{diff}\n\n'
            'Grade this work now: explore the repo read-only if you need '
            'more context, then call submit_verdict exactly once.'
        )
        said = await self._grading_session(
            'evaluator', load_prompt('evaluator'), prompt, graded_str)
        findings = [f for f in said.get('findings') or [] if isinstance(f, dict)]
        record = {
            'trigger': trigger,
            'step_index': step_index,
            # Skeptical: silence is never a PASS, and it is not a finding
            # either, so it goes by its own name.
            'verdict': said['verdict'] if said.get('verdict') in ('PASS', 'NEEDS_WORK')
            else 'NEEDS_WORK' if said.get('verdict') else NO_VERDICT,
            'findings': findings,
            'summary': said.get('summary') or 'the evaluator gave no verdict',
            'graded_workdir': graded_str,
            'graded_commit': sha,
            'tree': tree,
        }
        # Findings contract is {file, symbol?, note, severity}; live models
        # use varied prose keys (type/description/expected/...) — fold the
        # first alternative into `note` so resume rendering stays uniform.
        for f in findings:
            if not f.get('note'):
                for alt in ('detail', 'description', 'verdict_detail', 'expected',
                            'type', 'message'):
                    if f.get(alt):
                        f['note'] = str(f[alt])
                        break
        store.record_evaluation(attempt_id, record)
        logger.info(
            'EVALUATION ticket=%s attempt=%s verdict=%s findings=%d',
            ticket_id, attempt_id, record['verdict'], len(findings),
        )
        return record

    async def evaluate_consolidation(
        self, summary: ConsolidationSummary,
    ) -> ConsolidationSummary:
        """Grade an assembled fan-out; returns it with its `grade` (R111 DE-8).

        Fresh context, read-only tools, and the assembled diff alone - not the
        workdir's diff, which may hold the user's own unfinished work. Graded
        once and outside `EVALUATOR_CAP`, which counts passes over one ticket;
        when this session holds a ticket the record is kept on its attempt.
        No verdict, whatever the cause, is NEEDS_WORK.
        """
        from .prompts import load_prompt

        diff = summary.assembled_diff
        if not diff:
            return replace(summary, grade={
                'trigger': CONSOLIDATION_TRIGGER,
                'verdict': NO_VERDICT,
                'findings': [],
                'summary': 'not gradeable: no assembled diff',
            })
        if len(diff) > _DIFF_CAP:
            diff = (f'{diff[:_DIFF_CAP]}\n(cut at {_DIFF_CAP} of {len(diff)} '
                    'characters: read the files for the rest)')
        tasks = '\n'.join(f'- {r.id}: {r.task}' for r in summary.returns)
        try:
            record = await self._grading_session(
                'evaluator.consolidation', load_prompt('evaluator-consolidation'),
                f'## What each specialist was asked\n{tasks}\n\n'
                f'## The assembled change, as reported\n'
                f'{summary.render_markdown(graded=False)}\n\n'
                f'## The assembled diff\n{diff}\n\n'
                'Grade this change now, then call submit_verdict exactly once.')
        except Exception as exc:  # noqa: BLE001 - a dead grader is not a PASS
            logger.warning('consolidation grading failed', exc_info=True)
            record = {'summary': f'the grader failed: {failure_text(exc)}'}
        grade = {
            'trigger': CONSOLIDATION_TRIGGER,
            'verdict': 'PASS' if record.get('verdict') == 'PASS' else 'NEEDS_WORK',
            'findings': record.get('findings') or [],
            'summary': record.get('summary') or 'the grader gave no verdict',
        }
        store = ExecutionStore(self.db, str(self.workdir))
        attempt_id = store.live_attempt(self.db_session)
        if attempt_id is not None:
            store.record_evaluation(attempt_id, grade)
        return replace(summary, grade=grade)

    async def _grading_session(self, name: str, instructions: str,
                               prompt: str, graded: str | None = None) -> dict:
        """One read-only grading run; no `verdict` key when it submitted none.

        A grader that read until its budget was gone, or stopped without
        submitting, is asked once more with nothing left to call but
        `submit_verdict`: minutes of reading should not end in silence.
        `graded` grades the given tree; without one, the evaluator's own workdir.
        """
        from pydantic_ai import Agent
        from pydantic_ai.exceptions import UsageLimitExceeded
        from pydantic_ai.settings import ModelSettings
        from pydantic_ai.toolsets import FunctionToolset
        from pydantic_ai.usage import RunUsage

        from .capabilities import will_think
        from .child_run import child_guards, run_child, unanswered
        from .limits import spend_limits
        from .tool_errors import error_feedback_toolset

        record: dict = {}

        async def submit_verdict(verdict: str, findings: list[dict],
                                 summary: str) -> str:
            record.update(verdict=verdict, findings=findings, summary=summary)
            return 'verdict recorded'

        settings: ModelSettings = ModelSettings(timeout=300)
        if self.thinking is not None:
            settings['thinking'] = self.thinking
        toolsets = [error_feedback_toolset([
            *reading_tools(Path(graded or str(self.workdir))),
            FunctionToolset([submit_verdict]),
        ])]
        thinks = will_think(self.model, self.thinking)
        agent = Agent(
            name=name,
            model=self.model,
            instructions=instructions,
            toolsets=toolsets,
            model_settings=settings,
            capabilities=self._cache_capabilities + await child_guards(
                self.models, self.model, toolsets, instructions + prompt,
                thinking=self.thinking),
        )
        # Its own accumulator, billed however the run ends.
        usage = RunUsage()
        limits = spend_limits(self.models, self.max_requests)
        try:
            seen: list = []
            try:
                await run_child(agent, prompt, usage=usage, thinking=thinks,
                                usage_limits=limits, seen=seen)
            except UsageLimitExceeded as exc:
                record.setdefault(
                    'summary', f'the grader ran out of budget: {exc}')
            if 'verdict' not in record:
                last_call = Agent(
                    name=name, model=self.model, instructions=instructions,
                    toolsets=[FunctionToolset([submit_verdict])],
                    model_settings=settings,
                    capabilities=self._cache_capabilities + await child_guards(
                        self.models, self.model, [], instructions + prompt,
                        thinking=self.thinking),
                )
                try:
                    await last_call.run(
                        'You cannot look any further. Call submit_verdict now, on '
                        'what you have seen. What you could not check is a finding.',
                        message_history=unanswered(seen), usage=usage,
                        usage_limits=spend_limits(self.models, usage.requests + 2),
                        model_settings={'thinking': False} if thinks else None)
                except Exception as exc:  # noqa: BLE001 - silence, by its cause
                    record['summary'] = '; '.join(filter(None, [
                        record.get('summary'),
                        f'the grader failed: {failure_text(exc)}']))
        finally:
            if usage.requests:
                self._bill(usage)
        return record


def json_steps(raw: str) -> list[dict]:
    import json

    return json.loads(raw)
