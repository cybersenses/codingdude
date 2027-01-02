# CodingDude — Feature Roadmap

Product-level shortcomings and the features that would close them. Not a spec:
each item names the **problem**, the **impact**, and the **desired behaviour**.
Status is one of `open`, `in-progress`, `done`.

---

## R1 — See what the agent rendered (visual results + vision-in-the-loop)
**Status:** done · **Area:** observability / verification / UI · **Surfaced by:** the StyleSeed pixel gate

Shipped: an `inspect_image` agent tool (`vision.py`) that routes any Workdir
image through the configured `models.vision` model and returns the critique as
text — so a pixel gate can be judged, not just rendered (IMAGE_INSPECTED trace
events record every inspection); a shell capture hook that auto-registers
image files a command creates as RENDER_CAPTURED events; and Renders-tab
pairing — renders named `*-dark`/`*-light` or `*-before`/`*-after` display
side-by-side as comparisons. The gallery itself (workdir image scan + session
grouping) predates this item.

### Problem
CodingDude (and its skills) can **produce** visual results — screenshots from the
pixel gate (`ss-verify` / `webapp-testing`), the gate preview
(`.scratch/gate-preview.py`), UI shots (`.scratch/ui-shots.py`) — but there is **no
feature to display them**:

- The agent **cannot see images** through its tool channel, so a visual gate can
  only be *rendered*, never *judged*. During this session the gate was reported as
  "rendered, not verified" for exactly this reason.
- The **user** must open files by hand (`.scratch/ui-dark.png`, `.scratch/gate-dark.png`).
  Nothing in the UI surfaces them.
- Renders land as **gitignored scratch files** with no link to the run/session that
  produced them; they are not attached to a message, the trace, or the session.

### Impact
- The **pixel gate stops at render** — the highest-value verification (does it
  actually look right?) cannot be closed by the agent autonomously.
- Rendered evidence is effectively invisible unless someone remembers the path.
- No before/after or light/dark comparison, so regressions in appearance are easy to miss.

### Desired behaviour
- **Run attachments:** images produced during a run are captured and attached to the
  run/session (surfaced on the trace and/or the chat timeline), not left as orphan files.
- **A "Renders" surface:** a panel (or gallery) showing the run's images grouped by run,
  with **light/dark** and **before/after** side-by-side.
- **Vision in the loop:** screenshots are routed into the agent's own context (vision
  model) so it can critique what it rendered and iterate the pixel gate to a pass.
- **A capture hook/skill default:** any render-producing command (screenshot, `ss-verify`,
  `webapp-testing`) automatically registers its output so it is displayed.
- Persist renders with the session (or reference them from the trace) instead of relying
  on ignored `.scratch/` paths.

### Acceptance (rough)
- After a run that renders a UI, the user opens the session and sees the screenshots
  in-app (dark + light), and can compare against a previous run.
- The agent, when running a visual gate, states "verified" only when it has actually
  inspected an image it can see.

### Evidence / notes
- Session artifacts: `.scratch/ui-dark.png`, `.scratch/ui-light.png`,
  `.scratch/gate-dark.png`, `.scratch/gate-light.png`.
- `webapp-testing` skill note: *"CodingDude routes screenshots to its vision model —
  make sure the PNG actually reaches the model before judging it."* Today it does not
  reach the agent.
- The `ss-verify` pixel gate is currently **skipped/rendered-only** in CodingDude.

---

## R2 — Agent appears to hang after the user replies
**Status:** done · **Area:** run lifecycle / event stream / UI feedback

Shipped: `/runs/{id}/alive` watchdog probe (true while the run's worker
process lives); the UI no longer fakes a finished run on SSE error — it
reattaches with backoff while the run is alive, says "lost connection" after
repeated failures, and concludes cleanly (reloading persisted messages) when
the worker is already gone; a client watchdog shows "still working… (no
output for Ns)" when a live run is quiet past 30 s instead of looking idle.

### Problem
During a session the user replied to a question but the agent showed no visible response for a
while — it looked hung — until they prodded ("did you hang up on the last task?"). It is unproven
whether the run was actually stalled, the UI failed to show progress, or an event was dropped.

### Impact
Users can't tell whether the agent is working, waiting, or dead — so they re-prompt or lose trust.

### Desired behaviour
- An immediate, unambiguous "working" state when a reply starts a run.
- A watchdog: if a run is alive but emits nothing for N seconds, show "still working…" instead of
  looking idle.
- Guarantee every user reply reliably starts (or resumes) a run, with a clear error when it can't.

### Evidence / notes
- Observed 2026-09-11: after the user answered a question the agent appeared to hang; the user
  asked "did you hang up on the last task?", after which it continued.
- Suspects: run-start not surfaced promptly; a dropped/missed SSE or gate event; a polling gap.
- Needs a repro and a look at the worker → server → SSE path and the UI run-state indicator.

---

## R3 — Context management system
**Status:** done · **Area:** engine / LLM reliability

Shipped: `ContextManager` (token estimation, per-model limits via
`models.context_limit` config or the known-limits table, importance scoring,
`plan_compaction`), token- or char-threshold auto-compaction wired into
`engine.run` with importance-based retention, compaction summaries stored as
retrievable Memory (RAG into future runs' instructions), a persisted
`context_tokens`/`context_limit` snapshot per session (provider-reported input
tokens preferred over the estimate), and a context meter in the session sidebar
(over 80% turns red).

---

## Original R3 problem statement (pre-implementation)

### Problem
CodingDude has **no real context management**. The only mechanism is `_maybe_compact()`,
which summarizes old turns into one message when the history exceeds a threshold. There is:

- No context window monitoring — we don't know how close we are to the model's limit
- No token counting — we estimate by character count, which is inaccurate
- No sliding window — old messages are summarized, not selectively retained
- No importance-based retention — a `git push` approval matters more than a `ls` output, but both are treated identically
- No RAG retrieval — context that falls off the window is gone forever
- No per-model context limits — different models have different windows, we don't adapt
- No automatic compaction trigger — compaction is manual and uses a hardcoded threshold

### Impact
- Long sessions silently degrade: the model loses access to earlier decisions, code, and context
- The context limit can be **overrun without warning**, causing API errors or silent truncation
- Important context (approval decisions, architecture decisions, user preferences) is treated
  the same as throwaway tool output
- The user has no visibility into how full the context is

### Desired behaviour
- A `ContextManager` class that tracks token usage per turn, per model context limits, and
  compaction state
- **Sliding window** with importance scoring: tool results with exit codes > architecture
  decisions > user preferences > small talk
- **Auto-compaction** when approaching the limit: summarize + retain high-importance context
- **Per-model context limits** loaded from the config or provider metadata
- A **`context_usage` field** on the run so the UI can show a context meter (e.g. 78% used)
- RAG-style retrieval of compacted context (the summary is embedded and retrievable)

### Acceptance (rough)
- A run with 200+ messages auto-compacts before hitting the context limit
- Important context (user decisions, approval results) survives compaction
- The UI shows a context usage meter
- Token counting is accurate (within 10% of the provider's count)

---

## R4 — First-class planning data (roadmap, tickets, designs in the database)
**Status:** done · **Area:** product / data model / UI

Shipped: `roadmap_items` / `tickets` / `design_decisions` tables (scoped by project
workdir, survives bounces), CRUD endpoints under `/planning/*`, an agent toolset
(`list_planning`, `update_roadmap_item`, `create_ticket`, `update_ticket`,
`record_decision`), and a Planning tab in the right panel. Closing a ticket
(agent tool or UI) stamps the current HEAD sha as the closing commit.

---

## Original R4 problem statement (pre-implementation)


### Problem
Roadmaps, tickets, design decisions, and handoff docs live as **markdown files the agent has
to remember to update**. They are not in the database, not in the UI, and not automatically
maintained. If the agent forgets to update them, they go stale (which happened with tickets
11/12/14/16 — the engine shipped but the tickets weren't updated).

### Impact
- Planning docs go stale silently — the user trusts them but they're wrong
- Work is invisible — there's no UI surface showing "what are we working on and what's left"
- Cross-referencing is manual — the agent has to read markdown files to know what's done
- No before/after or progress tracking — you can't see how the project evolved

### Desired behaviour
- **Database tables:** `roadmap_items`, `tickets`, `design_decisions` — first-class data with
  CRUD server endpoints
- **UI panels:** a Planning tab (or sidebar section) showing the roadmap, open tickets, and
  design decisions — sortable, filterable, with status indicators
- **Agent tools:** the agent can read/update roadmap items and tickets via tools (not just
  markdown file edits)
- **Auto-sync:** when the agent completes work, the related ticket/roadmap item is updated
  automatically (not by the agent remembering to edit a file)
- **Traceability:** each ticket links to the commits that closed it

### Acceptance (rough)
- The user opens the UI and sees the roadmap, open tickets, and design decisions — no
  markdown files needed
- The agent updates a ticket's status as part of completing work, not as a separate
  documentation chore
- All planning data survives a bounce (stored in SQLite, not in markdown)

---

## R5 — Sandboxed prototype environments (throwaway, previewable, disposable)
**Status:** done (tier 1 `b3ceefd`: worktree+venv lifecycle; tier 2: container tier — `sandbox_create` tier param, docker CLI subprocess, worktree mounted at `/workspace`, preview port mapping, gated promote unchanged) · **Area:** execution / prototyping / collaboration

### Problem
The agent runs everything in the user's real working environment. Prototyping
boldly — spinning up 2–3 competing approaches with real servers and databases —
risks clobbering real code. "Prototype with the user" therefore degrades into
talk plus small patches. There is no way to give the user a URL and say "click
this prototype".

### Impact
- Prototypes are conservative and half-real; architecture decisions get made on
  descriptions instead of clickable artifacts.
- Competing approaches can't be tried side by side.
- Failures during prototyping can damage the user's actual workspace.

### Desired behaviour
- One tool call spins up an isolated environment: ephemeral worktree + container
  (or venv) + seeded throwaway DB + preview URL surfaced in the session UI.
- The user can open and interact with each prototype; the agent can render and
  screenshot it (plugging into R1's vision loop).
- Environments are disposable: teardown on demand or when the session ends, with
  nothing written back to the real workdir unless the user promotes it.

### Acceptance (rough)
- The agent builds two competing variants of a small feature in separate
  sandboxes; the user clicks both via preview URLs and picks one.
- Teardown leaves the real workdir byte-identical.

---

## R6 — Living-artifact collaboration channel
**Status:** done — SSE push channel (`/sessions/{id}/artifacts/events` via `ArtifactStore.watch`); Artifacts panel consumes live events with poll fallback; ```mermaid fences in spec blocks render to SVG client-side (render-only). · **Area:** UI / collaboration / specs

### Problem
Design collaboration happens through flat chat text. Wireframes, state models,
and specs are prose or static screenshots. The `grilling`/`prototype` skills
interview well, but the *medium* is a text box — the user can't point at a
diagram, edit a spec inline, or pick between rendered options.

### Impact
- Misunderstandings survive until implementation because the user reviews words,
  not artifacts.
- "Pick one" decisions (layouts, state shapes, API designs) are clumsy in prose.

### Desired behaviour
- The agent can emit interactive artifacts to the session UI: editable spec
  blocks, choice cards with side-by-side previews, simple diagrams/wireframes.
- User interactions on an artifact (edits, picks, annotations) flow back into the
  conversation and into planning data (tickets/decisions).
- Skills (`grilling`, `prototype`, `to-spec`) use this channel as their default
  medium.

### Acceptance (rough)
- An ADR or spec written during a session is editable by the user in the UI, and
  the agent reads the edited version on its next turn.
- A "choose between two options" decision renders as two cards; the user's pick
  is recorded as a design decision automatically.

---

## R7 — Session-replay eval harness (regression-test the agent's process)
**Status:** done — real-session recording (`codingdude eval --record SESSION_ID`) + CI runner (`codingdude eval --scenarios DIR`, exit 1 on failure). Curation shipped: `keep_for_evals` session marking, timestamped session notes (run + offset), notes ride on `export_scenario`, Notes tab in the session panel (docs/specs/R7-curation-notes.md). Curated scenario *library* deliberately deferred (content, not mechanism). · **Area:** quality / self-improvement / evals

### Problem
`bench.py` exercises the engine with a scripted model. There is no way to record
a *real* session and replay it as a regression test of the agent's process: did
it ask before assuming, run the verification gates, update the ticket? Process
quality currently regresses silently.

### Impact
- Changes to prompts, skills, or engine behavior can't be validated — we find out
  by living through the regression.
- The self-improvement loop has no measurement; "better" is vibes.

### Desired behaviour
- Record real runs (messages, tool calls, trace events) into a replayable format.
- Replay through the engine with a scripted/mock model and assert on *process*
  properties: gates ran before completion claims, questions asked before
  irreversible steps, planning data updated, verification evidence cited.
- A curated set of recorded scenarios runs in CI alongside unit tests.

### Acceptance (rough)
- A deliberately broken skill (e.g. skips verification) fails the replay suite.
- The current release passes all recorded scenarios.

---

## R8 — Architecture guardrails (linter + contract-first codegen)
**Status:** done — `missing-contract` rule + stale-waiver ADR hygiene + `adr-contradiction` rule (a recorded decision referencing a module that no longer exists is flagged for revisit/retirement; waiverable). Deliberately deferred (information-thin): codegen from contracts. · **Area:** architecture / codegen / tooling

### Problem
Codegraph tells the agent what *is* connected; nothing tells it when what it's
*writing* violates the architecture — leaky module seams, duplicated behavior,
config drift. And there is no mechanism that keeps implementation honest against
an approved domain model: the agent can drift from its own spec. Recorded design
decisions are never consulted again.

### Impact
- Architecture erodes one convenient-but-wrong edit at a time.
- Specs and code diverge; the divergence is found in review or not at all.
- ADRs become decoration instead of constraints.

### Desired behaviour
- An architecture linter the agent runs before finishing: flags seam violations,
  duplicated behaviors, and boundary leaks using the deep-module vocabulary from
  `codebase-design`.
- Contract-first codegen: from an approved domain model, emit typed interfaces +
  failing tests as the skeleton; implementation fills the contract.
- ADR enforcement: when a change contradicts a recorded decision, the agent must
  surface the conflict and get the user to explicitly overturn the ADR before
  proceeding.

### Acceptance (rough)
- A PR that reintroduces a known-leaky seam is flagged by the linter.
- A feature built contract-first compiles against generated interfaces and its
  generated tests, and any deviation is an explicit, visible contract change.

---

## R9 — Resumable long-horizon work (crash-safe execution claims)
**Status:** done — `ExecutionStore.drift()` plan diffing (done-without-evidence, out-of-order steps) surfaced in `get_resume_state` · **Area:** engine / reliability / planning integration

### Problem
Wayfinder plans multi-session work, but execution state lives in one agent
session. Memory survives a bounce; *in-flight edits and progress* don't. A crash
mid-ticket loses the claim, the partial work, and the verification record.

### Impact
- Long tasks are fragile; recovery is manual archaeology over git status.
- Parallel or handed-off work can double-execute.

### Desired behaviour
- Tickets carry resumable state: claimed-by, plan, step progress, per-step
  verification evidence, so a fresh session picks up exactly where the last left
  off.
- Work claims are crash-safe: stale claims are detected and reclaimable.
- The agent's first move on a claimed ticket is "read the resume state", not
  "re-derive everything from git".

### Acceptance (rough)
- Kill the agent mid-ticket; a new session resumes it with no duplicated work and
  evidence for each completed step.

---

## R10 — Cost and latency telemetry per task
**Status:** done — `models.pricing` config, RUN_USAGE event, `by_model` and `by_request` (chronological per-request rows) breakdowns; Cost tab renders both. · **Area:** observability / engine / UI

### Problem
Neither the agent nor the user knows what a task cost (tokens, wall time, per
step) until the provider bill. Tradeoffs like "verify deeply" vs "fast draft"
are made blind.

### Impact
- No basis for cost-aware decisions; runaway runs go unnoticed.
- The user can't see where time/money goes (compaction? vision? sub-agents?).

### Desired behaviour
- Per-run and per-step token/cost/latency accounting, persisted with the session
  (R3 already snapshots context tokens — extend, don't duplicate).
- A UI panel showing cost per run/step; trace events carry the numbers.
- The agent can query its own budget mid-run and adapt (e.g. skip optional
  re-verification when over budget).

### Acceptance (rough)
- After a run, the UI shows tokens/cost/duration per step and total, within a
  small margin of the provider-reported usage.

---

## Backlog (unscoped)
_Open a new `## R<n>` section per item as it is identified._

---

## R11 — Per-project reference knowledgebase (curated library manuals)
**Status:** done (tracer `6d5a799`: ReferenceStore with incremental section index, search/read/staleness tools wired into `plugins.build_all`) · **Area:** knowledge / engine / UI · **Surfaced by:** the Pydantic-docs session

### Problem
When the user dropped the actual Pydantic documentation into the workdir, the
agent used it constantly and it measurably improved the quality and speed of
solutions. But this only worked because the user manually fetched the docs —
there is **no built-in place or workflow** for per-project reference material:

- No convention for where manuals live or how they get indexed.
- The agent has no way to *discover* or *query* the reference corpus; whether
  it helps depends on whether a file happens to be grep'd at the right moment.
- Docs go stale: nothing tracks which library version a manual covers vs. what
  the project actually uses.
- The pattern (fetch → store → retrieve) must be repeated by hand every project.

### Impact
- The single highest-leverage context intervention observed so far stays
  accidental instead of systematic.
- Hallucinated/outdated API usage persists when no manual is present.
- RAG summaries (R3 compaction) cover *this session's* history only — there is
  no durable, project-scoped knowledge layer.

### Desired behaviour
- A **per-project `references/` folder** (or tracked store) where manuals,
  API docs, ADRs of dependencies, etc. are stored — user-supplied or
  agent-fetched on demand ("pin the pydantic v2 docs for this project").
- **Agent tooling to use it:** a `search_references` / `read_reference` tool so
  retrieval is deliberate and cheap, not a lucky grep. Index at ingest
  (section-level), not at query time over raw dumps.
- **Freshness awareness:** each reference records the library version it
  documents; the agent is warned (or the reference flagged) when the pinned
  dependency in `pyproject.toml`/`package.json` diverges.
- **Skill guidance:** skills like `ss-setup`/`implement` prompt to check whether
  relevant references exist before relying on model memory.

### Acceptance (rough)
- A user can add a manual (file or URL) to a project and the agent can find and
  cite the right section mid-task without the user naming the file.
- A deliberately outdated manual produces a visible staleness warning tied to
  the dependency pin.

### Evidence / notes
- Proven pattern: ingesting real Pydantic docs during a session let the agent
  resolve multiple integration issues it would otherwise have guessed at.
- Rides on the existing workdir-scoped Memory infrastructure (R3) — likely an
  additional store + tools, not a new retrieval engine.

## R12 — Deterministic file-edit pipeline (edit_file reliability)

**Status:** done (commit `8f7a62d`; ticket #15 closed; 293 pytest, ruff/mypy clean).

### Problem
`edit_file` has corrupted files in 3+ recorded incidents (duplicated lines,
silent revert, a rewritten Notes component). Gates caught each, but every
incident cost a scripted-patch workaround. Root cause diagnosed in `tools.py:edit_file`:

1. `read_text(errors='replace')` — non-UTF-8 bytes become U+FFFD, and the
   write **persists the damage**.
2. Universal-newline round-trip converts LF files to CRLF on Windows Python —
   mixed line endings make the file look subtly corrupted.
3. No atomicity and no staleness check — concurrent writers resolve to
   last-writer-wins, observed as "silent revert".

### Desired behaviour
- Bytes-safe read: strict decode, non-UTF-8 → readable `ModelRetry`, never
  written back damaged.
- Newline-preserving round-trip (`newline=''` read/write).
- Atomic write: temp file + rename.
- Post-write verification: re-read, assert expected content, rollback on
  mismatch.
- Staleness guard: refuse (retryable) if the file changed on disk since the
  agent last read/edited it.

### Acceptance
- Tests reproduce the three observed corruption modes at the FunctionToolset
  seam; `write_file` shares the same write primitive.

### Evidence / notes
- Decision #8. Spec: `docs/specs/R12-edit-pipeline.md`.


---

## R13 — Isolated delegated agents

**Status:** done (ticket #19)

**Theme (b): long-horizon / multi-agent orchestration.** `delegate` today runs
unisolated in the main workdir and returns one opaque blob.

### Scope
- Delegated sub-agents run in a **worktree sandbox by default** (R5 tier-1);
  container tier when the parent flags the task risky; merge only via
  `sandbox_promote` (approval-gated).
- **Nested-run visibility**: `DELEGATION_STARTED` / `DELEGATION_PROGRESS` /
  `DELEGATION_COMPLETED` trace events; UI shows delegation as a nested run with live output.
- **Inherited approvals**: delegation tool calls resolve through the parent
  run's approval policy — no separate grant path.
- **Budget ceiling**: config-driven `max_requests` / `max_cost_usd` per
  delegation; abort with readable `ModelRetry`; cost attributed to the parent
  session via R10 telemetry.

### Explicitly out of scope
- Wayfinder / cross-session handoff plumbing in code — the R9 state layer
  already exists; it stays a skill concern.

### Evidence / notes
- Decision #9 (round 4, approved). Spec-level only this session.

## R14 — Contract-first discipline + mid-run index refresh

**Status:** done

**Theme (c): deeper code understanding.** Thin slice of the deferred R8
contract-first codegen; no DSL, no generated stubs.

### Scope
1. **Contract convention**: specs may carry a  section — typed
   signatures + test names the implementation must satisfy.
2. **Archlint rule**: every exported symbol named in a spec's Contract section
   must exist in code and be referenced by at least one test; violation = soft
   finding (fix or explicit waiver, matching R8's model).
3. **Mid-run refresh**: codegraph index + archlint re-run best-effort after
   each fix-loop iteration so long sessions don't lint stale code.

### Deferred until R12 lands and proves out
- Generated interface stubs, contract DSL, automatic conformance checking.

### Evidence / notes
- Decision #10 (round 5, approved). Spec-level only this session.

## R15 — Research pipeline

**Status:** done

**Theme:** curated web research persisted into the reference knowledgebase.

### Shipped
- `src/codingdude/research.py`: `build_research_toolset(workdir)` -> `save_research(topic, markdown, replace=False)` writing `reference/research/<slug>.md`.
- Validation: non-empty doc, `As of:` stamp, at least one source URL; refuses clobber unless `replace=True`.
- Process discipline in tool docstring: decompose into subtopics, <=5 reliable sources per subtopic, +5 escalation only on wild disagreement, soft ask_user validation gate, freshness via human-triggered re-research.
- Registered in `plugins.build_all`; saved docs auto-index into ReferenceStore (`search_references`) — no new retrieval path.

### Evidence
- Commit `2127571`; 312 pytest passed (+7 in `tests/test_research.py`), ruff clean, mypy clean.

## R16 — Delegation task briefs (subagent context shipping)

**Status:** done (ticket #21, commit `ff39a2b`).

### Problem
Delegated subagents received only the raw `task` string — no verified symbols, no
contract excerpts, no budget — so they re-explored the codebase from scratch and
drifted out of scope.

### Shipped
- `DelegationBrief` (verified symbols + contract excerpt + request budget) compiled
  into the subagent system prompt by `build_brief` / `brief_prompt`.
- `delegation_id` links DELEGATION_STARTED/COMPLETED trace events to the parent run.

## R17 — Write-capable delegation via sandbox exec

**Status:** done

### Problem
Delegation was read-only; any change required the parent to do the editing, which
defeated the point of delegating implementation work.

### Shipped
- `delegate(task, write=True)` grants the subagent exactly one extra tool:
  `exec_in_sandbox`. Writes stay in the sandbox tier.
- The subagent changes cross back to the parent as a git diff — the main tree is
  never touched directly, and no-sandbox environments error without mutating anything.

## R18 — Non-blocking post-run tail

**Status:** done

### Problem
Memory extraction (one bounded LLM call, ~24–90s) blocked , so
the user stared at a spinning UI for up to ~90s after every run — pure friction.

### Shipped
-  returns immediately after usage accounting; extraction ∥ claims
  audit run as a background tail () — same events, same 120s caps.
- The next turn drains pending tails (, 300s bound)
  before its prompt is assembled, so extraction always lands before it matters.
-  public for shutdown/tests; silent extraction catch now
  logs with context.

## R19 — Project bootstrap defaults

**Status:** done

### Problem
New projects (observed on BreweySoft) start bare: no reference folder, no
codegraph index until first-run auto-bootstrap, no ROADMAP.md scaffolding.
The agent has to be told what "ready" looks like.

### Proposed
ensure_project_scaffold(workdir) run at project creation / first session:
reference/ (+ reference/research/), .codegraph init (reuse
ensure_codegraph_index), ROADMAP.md stub with the standing-rules header,
optional CONTEXT.md stub. Idempotent; never clobbers existing files.

### Shipped
- Codegraph boot with visible outcome: `boot_codegraph` (#33, b1172bd).
- `ensure_project_scaffold` (#31): idempotent creation of reference/,
  ROADMAP.md, CONTEXT.md; wired into engine.run beside boot_codegraph;
  scaffold results ride the CODEGRAPH_BOOT trace event.

## R20 — Roadmap-vs-ticket guidance (agent logs tickets when asked to log roadmap items)

**Status:** done

### Problem
When the user says "log this on the roadmap", the agent logs a ticket instead.
Process guidance is missing: tickets and roadmap items are different artifacts
(ticket = unit of work; roadmap item = R<n> section in ROADMAP.md, canonical).

### Proposed
1. Strengthen the standing rule in the agent's system prompt / project notes:
   every roadmap-worthy request creates BOTH an R<n> section (ROADMAP.md,
   via upsert_roadmap_md) AND a tracer ticket, linked by R-id.
2. Add a `log_roadmap_item(title, body)` convenience tool that does both in
   one call, so the agent cannot get it wrong.
3. Planning tab already reads ROADMAP.md (md-as-source-of-truth) — no UI work.

## R21 — Shell tool: pipe-inheritance hang in run_captured
**Status:** done

Fixed (ticket #34): run_captured polls proc.returncode instead of communicate()/proc.wait() (both wait for pipe EOF on Windows; a grandchild inheriting stdout/stderr kept finished commands blocked to timeout, killed and output lost). Kill only if still running at deadline, then drain pipes with 1s-per-readline grace. Regression: tests/test_run_captured.py::test_run_captured_returns_when_parent_exits_despite_grandchild. Side effect: git push no longer hangs. on Windows. Root cause confirmed: `run_captured` (tools.py:97) awaits `proc.communicate()`, which waits for pipe EOF, not process exit. A grandchild inheriting stdout/stderr keeps the pipe open after the parent exits, so the tool blocks to timeout, returns "timed out", and loses real output. Reproduced deterministically: `.scratch/repro_shell_hang.py` (parent exits 0.1s, run_captured(timeout=5) waits full 5s → None). Also explains earlier git push "hangs" and possibly the 261s mid-session stall.

## R22 — AST-powered agent understanding (structural edits + semantic diffs)
**Status:** done

Leverage the existing tree-sitter/codegraph AST infrastructure (already used for navigation, dead-code, arch-lint) in two spots with observed payoff:

1. **Symbol-based edit application** — edit tool that takes (symbol, new body) instead of line offsets; eliminates stale-edit "file changed since read" refusals.
2. **AST-aware diff/claims feedback** — parse before/after, report semantic changes (symbols touched, signature changes) to strengthen claims verification and post-edit feedback.

Explicitly out of scope: ASTs as a replacement for LLM intent understanding; building type/dataflow analysis (mypy/pyright already gate this).

Assessment: viable, low-medium effort per item, reuses existing parsers.

## R23 — CI stability on GitHub Windows runners
**Status:** done

14 test failures in CI (run 34984478320) that pass locally on the dev machine: test_sandbox (6), test_interactive_approvals (2), test_mcp, test_render_persistence, test_server, test_shell (2), test_tools. Likely Windows-runner environment differences (temp paths, spawn behavior, git config). Goal: CI green so GitHub notifications only fire on real regressions.

## R24 — File-tools hardening: unique atomic-write temp names
**Status:** done

`_atomic_write` (tools.py) uses a deterministic `<name>.codingdude-tmp` path; two concurrent writers to the same target collide and the second open() fails with WinError 32. Repro: .scratch/repro_tmp_collision.py (399/400 collisions). Fix: unique tmp name + retry on PermissionError for os.replace.

## R25 — Tool runtime errors feed back to the agent (3 strikes)
**Status:** done

Unexpected exceptions inside tools (OSError/WinError 32, NameError, ...) used to propagate out of the toolset and kill the run immediately. codingdude/tool_errors.py adds a ToolErrorFeedback wrapper toolset: unexpected tool exceptions become ModelRetry messages the model can act on (tool name + cause + hint). Control-flow exceptions (gates, approvals, deferrals, cancellation, ToolFailed) pass through untouched. Retry budget raised from 2 to 3 (PromptAssembler.agent default), so the agent gets 3 tries to self-correct before the run aborts. Wired for the main agent (engine.run) and delegation sub-agents. Tests: tests/test_tool_errors.py.

## R26 — Multi-language tooling support (parked assessment)
**Status:** done

Minimum language support: C#, C++, C, JavaScript, TypeScript, HTML, CSS, Rust, Go, Kotlin.

Tier 3 (full: edit_symbol + AST diff + navigation) via tree-sitter registry `langs.py`:
- Already shipped grammars: JavaScript, TypeScript (jslang.language_for)
- To add: tree-sitter-c, -cpp, -c-sharp, -rust, -go, -kotlin
- edit_symbol / describe_ast_change / find_definition / find_references dispatch via registry; Python keeps stdlib-ast path
- Tracer: TypeScript first (grammar exists)

Tier 2 (HTML/CSS): navigation only — symbol semantics differ (tags/selectors); no structural edit_symbol.

Approved plan (2025): registry → TS tracer → grammar batch → HTML/CSS tier-2. Risks: Kotlin grammar maturity, brace-language indentation, CRLF re-verification per language.

**Question answered:** file-level tools (read/edit/grep/glob/run) are language-agnostic today; symbol-level intelligence is Python-only.

Per-tool status:
- Python-only (stdlib ast): edit_symbol, describe_ast_change, find_definition, find_references, arch_lint
- Multi-language (tree-sitter): codegraph (search/callers/callees/impact), find_dead_code (vulture + JS/TS tree-sitter)
- Language-agnostic: file tools, run_command, gates (configured), sandbox/worktrees/delegation

Gaps to close only if broad language support becomes a requirement:
1. Extend edit_symbol/AST diffs to tree-sitter grammars (per-language symbol queries; brace/indent semantics differ) — the natural path, parser already shipped.
2. Verification gates: pytest/ruff/mypy contract is Python-specific; other languages need their own gate config.
3. Dead-code/lint coverage thin outside Python + JS/TS.

Decision: do NOT build speculatively. Revisit when a non-Python project becomes real usage.

## R27 — Edit-tool match hardening (aider-style SEARCH/REPLACE matching)
**Status:** done

Port aider's layered matching (exact, whitespace-flexible, blank-line tolerance, `...` elision — skip fuzzy) into edit_file via new editmatch.py, plus did-you-mean feedback on no-match. Keep all existing safety: uniqueness rule, _atomic_write, write-verify+rollback, staleness, CRLF byte-faithful handling, AST summary.

## R28 — Process registry: tracked shell processes with HITL visibility
**Status:** done

**Problem (from myai usage):** agent spawns background/detached processes; when the parent shell exits the agent loses track, and HITL has no visibility of running shell processes.

**Decision:** spawned processes survive as **registered orphans** — tracked, killable, cleanable later. True **interactive stdin** is required (agent can write to live processes). Build phased:

- **Phase 1** — visibility-only ProcessRegistry: shell tool records command/pid/started/status; trace events + `/processes` endpoint so HITL sees every process. No behavior change. Uses the R21 exit-fast signal to flag spawned-background children.
- **Phase 2** — agent tools over the registry: `kill_process`, `poll_output` (and stdin write); approvals apply to writes.
- **Phase 3** — persistent interactive shell sessions (PTY), streaming output to frontend via SSE.

**Windows note:** Job Objects are the correct tracking primitive (PIDs recycle; killing parents doesn't kill children). R21 pipe-EOF logic lives at this layer.

## R29 — Frontend reconnect resilience: resume live run after crash/reopen
**Status:** done

**Problem (from myai usage):** frontend crashed mid-run; on reopen, chat did not reconnect or catch up to the run's progress. SSE mid-run reattach exists server-side (E2E-tested) but the frontend doesn't exercise it on boot. Scope: on load, check `/runs/{id}/alive` and reattach to the live stream; render missed events; surface reconnect state in UI.

## R30 — Post-run tail: zero-wait run finish + faster memory extraction
**Status:** done

Zero-wait run finish + faster extraction. Verified live: RUN_FINISHED lands immediately; extraction ~12s; MEMORY_EXTRACTED before/after tail confirmed; UI settles instantly, stop-button flicker (worker-alive-during-tail listed as active) fixed via active_runs excluding terminal-delivered channels (752e080).

Shipped `76f57d7` (tickets #59/#60): RUN_FINISHED emits immediately after persistence; pending tail drains afterwards (bounded 150s, before worker exit) so extraction is never lost. Extraction input trimmed (known 50→25, transcript 12000→6000). Verification pending: next live run should show UI settle in <1s at RUN_FINISHED with MEMORY_EXTRACTED landing shortly after in the trace.

Observed live: run settles only ~94s after work completes because worker._finish_run drains the post-run tail (memory extraction) BEFORE emitting RUN_FINISHED. User-perceived wait budget: 15s. Two work items: (1) emit terminal event first, then drain tail bounded before worker exit; (2) shrink extraction input/prompt to cut actual extraction latency.

## R31 — Run-end determinism & process visibility
**Status:** done

Worker still wedges after drain on some runs (trace ends at MEMORY_EXTRACTED, worker never exits; UI stuck until manual stop) — recurring Windows asyncio/Proactor teardown wedge. Two-pronged: (1) make worker teardown fail-safe so it can never hang the UI, (2) surface every spawned process in the UI until it exits, so hangs are diagnosable from the frontend instead of trace archaeology.

## R32 — Language registry expansion: Java, PHP, config languages, Bash
**Status:** done

Per research (reference/research/language-support-priorities.md): add Tier 3 Java + PHP, Tier 2 JSON/YAML/TOML (HTML/CSS pattern), Bash. R26 batch pattern: `_<lang>_spec()` in langs.py, suffix branch in spec_for, pyproject deps, tests.

## R33 — Review automation (Bito-inspired)
**Status:** done

Mirror Bito's highest-value capabilities: automated PR summaries and automated code review with fix application. Research source: bito.ai (PR review agent, one-click fixes, model router). Model router deliberately deferred — lowest alignment with current trajectory.

Shipped: #66 pr_summary tool (commit list + diff stat + AST semantic summaries, `0cc5c28`); #67 post-push review directive — git_push returns the pushed range and mandates the review→verify→fix→gates loop, never auto-pushes (`e445c05`); #68 review checklist mandates codegraph impact analysis + verified-only findings (`404ca97`).

## R34 — Human interface & cowork (Monaco editor)
**Status:** done

Overhaul the human interface for cowork: humans can see, browse, and edit code alongside the agent. Monaco editor (microsoft.github.io/monaco-editor) as the editing surface, backed by a sandboxed server file API. All writes — human or agent — go through the same validation rails (workdir sandbox, atomic write, staleness registry).

## R35 — IDE layout (VS Code-inspired)
**Status:** done

Restructure frontend to VS Code spatial grammar: activity bar, center editor (Monaco tabs), right agent-chat panel, bottom dock (Terminal/Trace/Processes), status bar. Deliberately not a 1:1 copy — visual identity stays ours; uniqueness: agent chat as first-class, trace stream, HITL approvals.

Phases:
1. Move existing panels to VS Code positions (Files/editor center, chat right, dock bottom).
2. Activity bar + bottom dock structure.
3. Visual identity pass.

## R36 — Agent-core hardening (decomposition, token accounting, vision)
**Status:** done

Informal backlog formalized: engine.run decomposition (maintainability of the highest-traffic method), H7 streaming-vs-usage token accounting (reconcile streamed deltas vs final usage), R1 vision half (engine-side image attachment/passing).

## R37 — Selection AI actions in editor
**Status:** done

User highlights code in the editor and gets one-click agent actions (Explain, Fix, Optimise, Improve, …). Each action starts a scoped agent run on the selected snippet.

## R38 — Visual aids (waterfall, semantic diff summary, impact graph)
**Status:** done

Big-picture visual aids for humans, per reference/research/agent-activity-visualization.md (all zero/minimal new deps).
Phase 1 — Run waterfall: hand-rolled SVG span timeline (TOOL_CALL_START/END brackets, delegations nested) in a new DockPanel tab; optional Chrome Trace Format export.
Phase 2 — Semantic change summary: reuse astdiff.describe_ast_change beside the Diff tab; extend TS via tree-sitter.
Phase 3 — Dependency/impact mini-graph: AST/tree-sitter import edges for edited files rendered via existing Mermaid flowchart component.

## R39 — Skill rigor upgrades (from agency-agents review)
**Status:** done

Adopt 4 ideas from the agency-agents repo review into our skill library: standard skill skeleton with success signals, post-mortem template + hypothesis timebox in diagnosing-bugs, triage markers + no-drip-feed in code-review.

## R40 — Engineering persona distillation
**Status:** done

Adopt behavioral techniques (not personas) from agency-agents Engineering Division: (a) Minimal Change Engineer scope discipline into surgical-patch; (b) three-level explanation + inspection-coverage honesty into caveman-explore.

## R41 — Persona checklist distillation + specialty-actions seam
**Status:** done

Strip the idea-value from all agency-agents personas (~130, 23 divisions) into versioned reference checklists per specialty, indexed via search_references. Later: a specialty-actions seam so users can invoke these as actions on the systems CodingDude builds. Explicitly NOT adopting personas as identity.

## R42 — Human code comprehension (user-facing views of generated code)
**Status:** done

Second feature thrust: tools that help a HUMAN understand the code the agent generates — call graphs, structure views, dependency maps of the produced code itself (not run telemetry). Audience shift: agent introspection (R31/R35/R38) stays, but new work must derive from user value.

## R43 — Human comprehension wave 2 (research-backed)
**Status:** done

From reference/research/human-code-comprehension.md (As-of 2026-09-20). Five user-facing features: repo Q&A with citations, module architecture map (C4-lite), trust-my-tests report, code tour of a run, auto design doc/ADR.

## R44 — Friction fixes from SteroidsEngine usage
**Status:** done

Fixes surfacing from real SteroidsEngine usage.

## R45 — Static analysis: control-flow graphs
**Status:** done

CFG of basic blocks per function, unreachable-code analysis, green/red Mermaid HTML render (user request).

## R46 — CFG analysis for agent + HITL
**Status:** done

Control-flow graph analysis exposed both ways: agent tool (dead-code detection during work) and human UI panel (green/red basic-block view of generated code). Build on cfg.py::build_cfg seam from #152.

## R47 — Analysis hardening
**Status:** done

Security + verification gates from the local-agent tooling research. Adopt: T1 security gate on edits (Bandit + gitleaks), T2 mutation testing into trustreport (mutmut), T3 conditional Semgrep custom rules, T4 parked perf smoke (cProfile tool). Rejected: Zoekt/SCIP, Joern/CodeQL CPG, symbolic execution, Docker sandbox (per existing design decision), local LLM.
## R48 — Project onboarding: convention discovery on first run

**Status:** done

An agent taking over a project (from another agent or fresh checkout) had no
enforced step to discover where work is tracked, so work went unlogged.
Closed by: first-run onboarding (no 'Project conventions:' workdir memory ->
directive injected into instructions, PROJECT_ONBOARDING surfaced in the
CODEGRAPH_BOOT event); the agent must discover tracker/gates/docs, confirm
with the user, and bank a durable memory record. Standing built-in directive:
open a tracked item before non-trivial work. Tests: tests/test_onboarding.py.

## R49 — Referential solutions memory
**Status:** done

Referential memory: structured problem→solution records (kind='solution' in the memory table), a record_solution/lookup_solutions tool pair, and forced recall — solutions are always injected into session instructions (bounded), not left to RAG chance. Motivated by repeated identical mistakes across SkyborneRealms sessions.

## R50 — User-managed LLM configuration
**Status:** done

Expose model/provider configuration as a managed, validated resource: GET/PUT /config/models, GET /config/providers (key presence only, never values), validated atomic writes with pre-save model construction, plus a frontend Settings page.

## R51 — Open-source release: AGPL-3.0 + dual licence + CLA + trademark
**Status:** done

Open-source release under AGPL-3.0 with dual commercial licensing, trademark protection, CLA, and generated-code-ownership terms. Plan id 40.

## R52 — Product requirements & technical design docs
**Status:** done

Gap: repo had per-feature specs and ADRs but no product-level PRD or technical
design doc — and no general tooling for either. Closed by: PRDs and tech designs
as first-class planning artifacts (mirroring R4 roadmaps/tickets) — `prds` and
`tech_designs` SQLite tables, CRUD endpoints under `/planning/prds` and
`/planning/designs`, six agent tools (`create_prd`/`read_prd`/`update_prd`,
`create_tech_design`/`read_tech_design`/`update_tech_design`), Planning-tab UI
sections, and `prd` + `tech-design` skills shipped to every project via
`.codingdude-seed/skills/`. Mirrored to GitHub issue #14.

## R53 — Automatic GitHub issue mirroring for planning items
**Status:** done

Standing convention (user-mandated): every ticket/roadmap item is logged
locally first, then mirrored to a GitHub issue — enforced in code because
agent discipline proved unreliable. Closed by: `gh_mirror.py` (`GitHubMirror`
— best-effort gh CLI boundary: create issue, close as completed, ensure green
`done` label; probes gh/remote/auth once per workdir and never blocks or
raises), additive `gh_mirror` mapping table (workdir, kind, local_id →
issue_number), hooks inside `RoadmapStore` creates/done-transitions plus the
ROADMAP.md paths (agent toolset and server endpoints), and a
`[planning] github_mirror` config knob (default on). Graceful skip when gh,
auth, or a GitHub remote is absent. Mirrored to GitHub issue #55.

## R54 — Fix silent lost-update race on parallel same-file edits
**Status:** done

Root cause of recurring "edit reported success but didn't persist": parallel tool calls in one block run concurrently; two edits to the same file both read the same `before`, and the second atomic write clobbered the first (lost update) while both reported success. Reproduced deterministically with a two-thread probe. Fix: per-path `threading.Lock` serializing the whole read→write→observe critical section in build_toolset (wrapper on edit_file/write_file/edit_symbol). Regression test test_parallel_same_file_edits_both_survive (red pre-fix, green post-fix). Gates: 779 passed/1 skipped, ruff+mypy clean.

## R55 — Fix worker exit code 2: dash-leading run_id breaks argparse
**Status:** done

Run ids from `secrets.token_urlsafe` can start with '-'; argv `--run-id -x...`
then fails argparse parsing (exit 2) before the worker logs a single line —
surfacing as "worker exited unexpectedly (code 2) without finishing the run".
Fix: regenerate run ids until option-safe, plus a regression test.

## R56 — Docker smoke-test of setup/install path
**Status:** done

Verified in python:3.12-slim Docker container. uv sync works (needs full source incl. README — no pre-sync layer split possible). ruff clean; mypy reports 2 Linux typeshed false positives (restart.py Windows creation flags, code correctly os.name-guarded). pytest: 765 passed, 9 failed, 7 skipped — all 9 failures platform-specific (need docker CLI, gh stub path, Windows process-tree semantics). Server boots, seeds ~/.codingdude, /health OK (v0.4.0), serves freshly built UI incl. compressed logo. Windows-only steps (winget gh, github-mcp.exe, codegraph npm -g) don't apply on Linux by design. Artifacts: docker/Dockerfile.verify + .dockerignore committed. Semgrep not installed in image (security gate degrades to bandit/regex mode there); codegraph npm -g is platform-independent but was not installed. /health checked via docker exec (server binds 127.0.0.1). Build: docker build -t codingdude-verify -f docker/Dockerfile.verify .

Validate the install path end-to-end on a bare Linux environment via Docker: uv sync, gates, frontend build/serve, server /health boot. Document Windows-only steps that don't apply.

## R57 — SQLite 'database is locked' lockup: shared connection, no write serialization
**Status:** done

## Problem
Intermittent `sqlite3.OperationalError: database is locked` that hangs a run and the UI
("completely locked up"). Recurring: first observed 2026-09-28 (`RUN_ERROR` in trace
`G0SUN1seqSI`), still occurring 2026-10-20 during a docs edit + commit run.

## Prior mitigation (R-not recorded, shipped ~Sep 28)
`db.py`: `PRAGMA busy_timeout=15000` + `Database._commit()` retries 3× with 50/100/200 ms
backoff. This only *widens the window*; it does not serialize writers.

## Evidence (2026-10-20)
- `~/.codingdude/codingdude.db` 28.6 MB, `codingdude.db-wal` **25.5 MB** and growing —
  checkpoints are starved, i.e. a long-lived read snapshot or an orphaned transaction.
- Only one server (pid 8808) and one worker (pid 23868) alive; no stale processes, so the
  lock is transient contention, not a leaked handle.
- Server stdout is not persisted (`server.log` holds only the banner) — the failure is
  invisible after the fact. Diagnosability gap.

## Findings (measured by the #223 harness; supersedes the suspicions below)
1. **No rollback, anywhere.** At diagnosis time no `rollback()` call existed in
   `src/`. Python's `sqlite3`
   opens a transaction before DML and leaves it open when a statement raises, so the
   doomed transaction keeps SQLite's write lock. Measured: after a rejected write
   `in_transaction` was `True`, and a second connection then failed with
   `database is locked` after 16.4 s (i.e. it waited out `busy_timeout` first). A
   long-lived process never releases it — this is the lockup, not the retry budget.
2. **`append_messages` sequence allocation was not atomic.** `MAX(seq)+1` then INSERT
   hands two concurrent appenders the same `seq`; the second trips
   `UNIQUE (session_id, seq)`. The server writes the user turn while the worker writes
   assistant turns to the same session, so the collision is by design, not by accident.
   `record_usage` alone (no sequence) never failed in the same 4-writer race.
3. **One connection shared across the server threadpool** is not a transaction boundary;
   CPython reports `InterfaceError: bad parameter or other API misuse`.
- Falsified: *lazy cursor iteration* (`references.py:177`) is `fetchall()`'d, so it pins
  no snapshot; and the retry budget was never the limit — the failures are structural.

## Progress
Phase 1 + fix landed with ticket #223. `Database` now connects through a
`sqlite3.Connection` subclass whose `execute`/`executemany`/`executescript` roll back
and re-raise, and whose `commit` retries while write-locked then rolls back — between
them covering `db.py` and every module that reaches `db._conn` directly, including the
31 call sites that commit through the raw connection; sequence allocation is a single
`INSERT ... SELECT`; and each thread gets its own connection via `threading.local`.
`tests/test_db_contention.py` asserts the three symptoms (red before, green after), and
`tests/test_db.py` covers the commit path (retry, give up, direct commit, rollback,
and the two interrupt cases).
Remaining: WAL ceiling/checkpoint policy. Server errors are now persisted to
`logs/server.log` — #239 landed: `configure_file_logging()` attaches the root
file handler (factored out of `serve()`), and the `strip_api_prefix` middleware
emits a `REQUEST_FAILED` ERROR record with the traceback for every unhandled
handler exception (uvicorn prints those to stdout only, which is lost once the
launching console is gone). Traceback capture verified red→green via
`test_unhandled_route_error_is_logged_with_traceback`. The WAL is now bounded
too — #238 landed: `PRAGMA wal_autocheckpoint=256` (≈1 MB, down from SQLite's
1000-page default) plus `Database.checkpoint_idle()`, run by the #148 janitor
every sweep via `asyncio.to_thread`: past a 4 MB soft threshold it attempts
`PRAGMA wal_checkpoint(TRUNCATE)` on a dedicated 1 s-busy_timeout connection
(busy readers surface as `busy=1`, as data rather than an exception), with a
documented 64 MB warning ceiling. Honest limit, probed by
`test_checkpoint_idle_survives_busy_readers`: a reader that pins the log
still blocks TRUNCATE — the mechanism bounds the WAL when checkpoints are
merely starved, and degrades to logged warnings (INFO on busy, WARNING past
the ceiling) if a pin never clears. Tests: `test_wal_autocheckpoint_is_bounded`,
`test_checkpoint_idle_*`, `test_janitor_checkpoints_idle_wal`,
`test_janitor_survives_a_failing_checkpoint`.

## Suspected causes (ranked, unverified)
1. One `sqlite3.Connection` per process shared across FastAPI threadpool workers
   (`check_same_thread=False`, no `threading.Lock`). Interleaved implicit BEGIN/COMMIT —
   `self._conn.execute(...)` in `artifacts.py`, `execution.py`, `memory.py`, `planning.py`,
   `projectnotes.py`, `references.py`, `roadmap.py`, `semantic.py` — can leave a
   transaction open, which holds the write lock.
2. Lazy cursor iteration while other threads write (`references.py:177`) keeps a read
   snapshot open → WAL can never be checkpointed (matches the 25 MB WAL).
3. Retry budget is only ~350 ms of backoff after a 15 s wait, and `execute()` itself is
   never retried — only `_commit()`.
4. Three+ writers on one file (server, worker, cli, evals) with no checkpoint policy
   (`wal_autocheckpoint` untouched, no explicit `wal_checkpoint`).

## Acceptance
- A repeatable stress harness that reproduces the lock red (concurrency ≥4 writers against
  a temp DB) — the diagnosing-bugs feedback loop. **Done (#223).**
- Single writer seam (connection-level lock or a write queue) so no two threads share an
  in-flight transaction. **Done (#223): per-thread connections, plus
  rollback-and-retry on both a failed statement and a failed COMMIT.**
- WAL bounded (autocheckpoint + explicit checkpoint on idle); documented ceiling.
  **Done (#238): wal_autocheckpoint=256, janitor-driven TRUNCATE past 4 MB,
  64 MB warning ceiling.**
- Server errors persisted to `logs/server.log`, not just stdout. **Done (#239).**


## R58 — Stale artifact expiry — dismiss orphaned choice/spec cards
**Status:** done

Pending `choice`/`spec` artifacts are never retired. `emit_choice_card` writes a row with `status='pending'` and the Artifacts tab + chat card render every non-answered row forever, so a card emitted by a run that was stopped, crashed, or simply ended unanswered reappears at every boot and accumulates (~7 found on the remote install, 2026-09-28 → 2026-10-10).

The answer path makes the dead ones harmless (`POST /artifacts/{id}/respond` only flips `status`), but there is no way to clear them from the UI other than picking a bogus option.

Fix:
- `status='dismissed'` as a distinct terminal state (not `answered` — no answer was given).
- `ArtifactStore.dismiss(id)`; `respond()` refuses a dismissed artifact so a stale card cannot be resurrected.
- `POST /artifacts/{id}/dismiss` endpoint + Dismiss button on pending cards (chat column and Artifacts tab).
- Dismissal is user-driven only — no automatic expiry, so a question the user has not read yet is never hidden behind their back.

Out of scope: anything that retires a card without the user asking.

## R59 — Dynamic dockable workspace (user-arrangeable panels)
**Status:** done

Every surface in the UI becomes a movable panel. Users drag tabs to split/merge/float, pop panels out to OS windows, save named presets, and the arrangement persists. Replaces the hard-coded five-zone flexbox shell (sidebar | explorer | editor | chat | bottom dock) with a docking layout engine.

Design: tech design #1. Implementation tracked as phased tickets (P0 refactor → P1 shell → P2 full catalogue → P3 persistence/palette → P4 polish).

**Progress.** P0 done (#226) — `App.jsx` 3288 → 1337 lines (historical: P0's count), panels/chrome/store extracted. P1 done (#236) — `dockview-react@8.6.1` (exact pin) renders five dockable panels (nav, explorer, editor, chat, diff) behind `?layout=dock`; the classic layout stays the default, so rollback is dropping the query flag. Preset geometry recorded by the gate (`tabs[<title>].width`): nav 256 / explorer 208 / chat 384 px, i.e. the requested 256/208/384, with the middle column taking the remainder (~652 px) — recorded, not asserted, because `pinSizes` redistributes the remainder per call. Monaco proven to reflow with its container in both directions (634 → 460 → 634 px) via `automaticLayout`; the hidden-then-revealed case is *not* covered, because dockview exposes no panel-level `setVisible` and ships no group action to click, so hiding a panel needs P3 UI. The new dependency costs **+98,152 B gzip / +420,269 B raw** in the main chunk (measured against a worktree build of `489594f`), over tech design §5's ~60 KB cap — so `Workspace.jsx` is now `React.lazy` and the engine loads only under `?layout=dock` (its own 97,883 B gzip chunk), leaving the default path at +442 B gzip. See `code-design.md` §R59 P1. P2 done (#243) — all twenty catalogue panels registered in the dock shell; store-backed panels read from one visibility-gated `sessionData` store (2 s scheduler tick, `document.hidden` pause, per-topic error capture, mount-parity first fetch) instead of per-tab polls; a `+ Title` panel bar opens closed panels until the P3 palette lands; the smoke gate's dock walk now opens and checks all 20 panels (exit 0). Request budget (untracked `.scratch/probe_budget.py`, this session): four panels open = 15 `/api` requests per 10 s, down from 31 before every store panel was visibility-gated — dockview keeps background-tab panels mounted, measured, contrary to P1's unmount assumption. Known limits: Graph keeps a per-tab effect (its fetch keys on `activePath`, which a `(topic, session)` key cannot express); `/sessions/{id}/diff` takes ~14 s server-side on the long-lived dev session (measured in-browser), so the diff panel shows `loading…` for that long; the unhide path is store-unit-tested only. See `code-design.md` §R59 P2. P3 done (#244) — layout persistence (`layoutStore.ts`, `cd-layout-v1`, debounced 400 ms writes off `onDidLayoutChange`, defensive restore that strips unknown panels / falls back to the default preset with a surfaced notice on corrupt, future-version or empty saves), shipped presets (default/debug/review/watching as placements validated by tests), and a command palette (`Ctrl+Shift+P`/`Ctrl+K`: show/hide, move, float/dock, presets, save-as, reset) replacing the P2 panel bar; reload persistence, preset round-trip and the corrupt fallback are probed end-to-end (untracked `.scratch/p3_persistence_probe.py`, 9/9) and the dock gate opens all 20 panels *through the palette* (exit 0; since R64, Waterfall is opened via the sidebar's panel-list row instead, so the palette path is proven for 19 of the 20). Not drag-based: the reload proof mutates layout via the palette; dockview's drag internals were not re-proven. P4 done (#245) - popout windows (`api.addPopoutGroup` over `/popout.html`, palette "Pop out <panel> to a window" + `Dock <panel>` back, failure notice on a blocked popup; probed end-to-end in `.scratch/p4_popout_probe.py`, which also caught that `show:` would land new panels inside a popout when the active panel was popped out - fixed, under test) and the classic shell retired: `?layout=dock` flag, the classic flex layout, the sixteen-tab DockPanel and `panes.ts` (removed) are deleted; the catalogue keeps the classic geometry as `GEOMETRY`; the smoke gate runs the dock walk at the bare URL (20/20 panels, exit 0). Drag-to-popout not re-probed (palette path only); popout geometry, per-project layouts, density and tab-overflow menu remain unimplemented (phase-4 options). See `code-design.md` R59 P4.

## R60 — Written claims must be checkable: claim checker + measured bundle cost
**Status:** done

## Problem

Six consecutive commits (`38fbc89` → `666fded`) each carried a written claim the code did not support, and each was found by a reviewer *after* publication: an invented second banner shape, a "hide the editor" step that hid nothing, panel geometry the gate never recorded, `1439` lines against a measured `1488`, and two filenames that named something other than the real module (historical: they were `db.py` and `ast_tools.py`).

The mechanism is identical every time: the narrative is written from the diff, in the same pass as the change, so nothing can contradict it. `pytest`/`ruff`/`mypy` test the code, not the prose describing it, and the mandated review runs after the push — so the discovery point is structurally guaranteed to be late.

## What shipped

1. **`tools/claim_check.py`** — checks the mechanically settleable half: paths in backticks exist (resolving bare basenames against the tracked tree, root-level files, directory claims; gitignored build artefacts are skipped as unverifiable), `path:LINE` references point inside the file, short hex refs name a real commit, "N lines" next to a single named file matches, and backticked identifiers appear in tracked **source** — that last check runs on commit messages only, because documents legitimately name other people's APIs and planned ones. Explicit `(removed)`/`(historical)` markers let a document discuss a file it replaced. Deliberately not checked: test counts (that is `gates.bat`'s job) and anything phrased in prose.
2. **`tests/test_claim_check.py`** — 47 tests, each check exercised on a claim that must be caught *and* a near-identical one that must not, plus a parametrised test holding every living document (`STRICT_DOCS`) to zero unsupported claims. Red-verified twice: by breaking a real doc count, and by running the suite in a `git worktree` of HEAD, where the gitignored-path bug failed 4 of the 7 documents.
3. **The unverified half gets a rule, not a tool**, recorded in the `RESCUE.md` trap table: a claim about behaviour, measurement or absence carries its probe — the command and its output — or the word *unverified*.

## What it found immediately

The checker's own first sweep flagged a bare package filename in `code-design.md`, which led to the real defect behind it: the P1 bundle-cost claim (≈17.4 KB gzip) counted two of three dockview packages and omitted `dockview-core` (390,319 B raw / 90,074 B gzip). Measured properly against a worktree build of `489594f`: the static import cost every user **+420,269 B raw / +98,152 B gzip** — 1.6× tech design #1 §5's ~60 KB cap — and §5's own instruction ("measure the built output before/after") had never been run. `Workspace.jsx` is now `React.lazy`, so the always-loaded entry moved **+880 B raw / +442 B gzip** and the engine's 97,883 B gzip chunk loads only under `?layout=dock`.

Also corrected by the sweep: a stale `App.jsx` size in `RESCUE.md` (~1488 → 1501), the `frontend/dist/` path, and the dockview typedef path.

## Consequences

- A stale count or renamed file in a living document now fails `pytest`, instead of waiting for a reviewer.
- The tool's first version produced 157 findings, almost all false (basenames resolved against the repo root only). Recorded in its docstring: a check that cries wolf is worse than no check.
- `gates.bat` now lints `tools/` along with `src` and `tests`, so the checker itself is held to the linter; the doc sweep rides on `pytest`.

## Not covered

Whether a mechanism works, whether a shape exists, and why an observation happened — five of the six original failures. Those need a probe, which no tool can supply.

## R61 — chrome-devtools-mcp as a standard default MCP server
**Status:** done

Add Google's chrome-devtools-mcp (Apache-2.0, npm `chrome-devtools-mcp`) as a seeded default MCP server so automated browser testing (screenshots, console, network, performance traces) is a standard capability. Spawn via npx with `--no-usage-statistics` and `--no-update-checks` (Google telemetry is on by default; opt out for a personal agent). Requires Chrome on the machine; absent npx means no entry, same as zai-vision (codegraph is gated on the codegraph binary instead).

Shipped (ticket #240): `chrome-devtools` entry in `_default_mcp_servers()` (`mcp_config.py`), seeded additively by `ensure_default_mcp` (user edits to an existing entry win; absent npx means no entry). Behaviour without Chrome on the machine: not yet verified (see code-design R61). NOTICE.md records the dependency (not vendored, so no Apache-2.0 redistribution obligation). Tests: `tests/test_mcp.py` seeding/skip tests.

## R62 — Claim gate: failure-mode prose must carry probe evidence
**Status:** done

Six consecutive commits shipped failure-mode claims a reviewer could not back ("silently returns 0", "can't miss a banner", "hides nothing"). The arithmetic half is gated by tools/claim_check.py; the failure-mode half is not. This closes it mechanically (ticket #241, shipped `1560772`, tightened after post-push review): a sentence in a commit message (or doc, on request) containing a failure-mode verb must carry a `[probe: ...]` annotation naming the command that demonstrated it, or state "not yet verified" — otherwise the check fails and the message is not committed. Default: on for --message-file, opt-in for documents (historical docs would scream). honest limit: the checker ran only when the agent remembered to run it, with no hook and no `gates.bat` step — recorded then as "a hook is a separate decision". That decision landed afterwards (#370, R62 follow-up): `.githooks/commit-msg` runs the checker on every commit (off per clone until `git config core.hooksPath .githooks`), and `record_review` runs the same checker over both review axes, so an unprobed failure-mode claim stops at the record a push must carry instead of after publication. Post-push review found and closed four holes (empty `[probe: ]`, a probe on a neighbouring bullet, `pecan never` matching `can never`, and the message-file default leaking onto documents in the same run); tests 43 → 47. Design notes: code-design.md §R62.

## R63 — Silent failure surfacing in dock panel mutations
**Status:** done

Pre-existing gaps logged during #234's review (ticket #242): Notes and
Standards swallowed mutation failures — Notes had five bare
`catch { /* transient */ }` blocks (keep-for-evals checkbox, add note, add
project note, resolve, delete) so a failed save silently discarded the user's
input or left optimistic UI lying; Standards had four unguarded mutations
(`saveDirectives`, `startEditSkill`, `saveSkill`) plus `deleteSkill`, which
removed the skill from the list regardless of the HTTP response.

Shipped (#242): every mutation catch surfaces through the same
`data-poll-error` Failure seam as the #234 loads — Notes via a `mutError`
line (which also reverts the checkbox and keeps the draft on failure);
Standards via an `errors.save` line (`saveSkill` failure keeps the editor
open so the body is not lost; `deleteSkill` checks `r.ok` before touching the
list). Failure rendering reuses the existing smoke-gate seam; the live-browser
failure path was not re-probed (the banner mechanism was probe-verified in
#234). Gates: vitest 117/117, build clean, eslint 0.

## R64 — Sidebar panel list — advertise every dock panel from the nav panel
**Status:** done

**Problem.** R59 P4 made the dock shell the only layout; the default preset mounts five panels and the other fifteen (Graph, Waterfall, Trace, Terminal, Processes, …) are reachable only through the command palette (Ctrl+K). Nothing on the default screen advertises that they exist — a user who does not know a panel exists cannot discover it.

**Fix.** The `nav` panel (Sidebar) gains a "Panels" section listing every catalogue panel except itself, each flagged open/closed from the live dockview api. Clicking a row shows an unknown panel through the same `runCommand('show:…')` path the palette uses (one source of truth for placement), and focuses an already-open one. Reactivity rides `onDidAddPanel`/`onDidRemovePanel`.

**Verification.** Pure seams under vitest/pytest (`panelListFor` derivation; verdict key for the new smoke probe), plus the dock smoke gate gains an end-to-end probe: click the Waterfall row in the sidebar and require the panel to render.

**Non-goals.** No hiding affordance per row (palette keeps that), no drag source from the sidebar, no reordering.

## R65 — discoverable, grabbable panel resize handles (sash affordance)
**Status:** done

The user reports the chat "window" as not resizable. Probe (2026-10-26, .scratch/probe_chat_resize.py) shows the dockview sash drag DOES work — chat 384 → 280 → 480px, persisted across reload — but the sash is a 4px element, resting colour = --ss-border (invisible), hover highlight delayed 0.5s, and dockview ships hit-area expansion only for `pointer: coarse` (touch). With a mouse the handle is effectively ungrabbable, which reads as "not resizable".

Fix: index.css — ±4px transparent hit-area skirt on fine pointers, immediate hover highlight (--dv-active-sash-transition-delay: 0s), resting line one step brighter than the border. Guard: ui_smoke.py gains a chat-resize step that drags the sash from 5px OFF centre (outside the bare 4px element, inside the expanded hit area), so the gate goes red if the CSS regression returns.

## R66 — Security scan remediation (2025 scan findings)
**Status:** done

Full security scan (bandit, semgrep auto, npm audit, pip-audit, manual auth/path/XSS review) tracks remediation here, highest risk first.

Findings and risk order:
1. HIGH (frontend) — dompurify 3.4.8/3.4.15 (via monaco-editor 0.56.0, mermaid 12.0.0) carry critical XSS bypass advisories (GHSA-cmwh-pvxp-8882 and ~8 more); katex prototype-pollution bypass and lodash-es (via chevrotain) high. Live chain: repo content -> agent mermaid fence -> Mermaid component (ui.jsx) -> mermaid->dompurify sanitize -> innerHTML. The sanitizer is the vulnerable component. Fix: npm audit fix (semver-range bumps). [FIXED #248, c261807]
1b. HIGH (python deps) — pip-audit (gap closed this scan): 36 advisories across 8 runtime deps. pyjwt 2.13.0 (14 advisories; fix 2.14.0/2.15.0), pydantic-ai + pydantic-ai-slim 2.40.0 (11; fix 2.53.0), mcp 2.1.1 (CVE-2026-59951; fix 2.2.0), urllib3 2.7.0 (3; fix 2.8.0), fastmcp 4.0.3 (2 GHSA; fix 4.1.2), filelock 3.32.6 (3; fix 4.2.1), certifi 2026.7.22 (fix 2026.10.19), opentelemetry-api 1.44.0 (fix 1.45.1). Fix: raise direct floors (fastmcp>=4.1.2, pydantic-ai>=2.53.0,<2.54) + uv lock --upgrade for transitives. The <2.54 ceiling was deliberate: pydantic-ai 2.54+ surfaces tool ModelRetry as ToolReturnPart instead of RetryPromptPart, breaking the R25 tool-error feedback loop; 2.53.0 already carries all 11 fixes. [FIXED #252, 733aa10] Ceiling since lifted by the #253 seam adaptation — floor is >=2.66.0,<3 (retry seam migrated to outcome='retried' semantics; stored retry-prompt history still loads; see code-design.md #253/R66).
2. MEDIUM — command-injection surface in gh_pr_create (tools.py run_captured: ' '.join(argv) + shell=True). title/body are agent-generated from repo content, unescaped into a shell string. Fix precedent: gh_mirror._git_origin resolves executables via shutil.which -> shell=False. [FIXED #249, 8c03183]
3. LOW — non-constant-time token comparison in five seams (nine compares): authorize (Bearer/cookie/query), /auth/check, /login, /runs/{id}/events (inline cookie/bearer/query), and the /runs/{id}/ws handshake. The first review round caught the last two surviving as plain ==/!= after the initial fix covered only three. Fix: one _ct_eq helper (secrets.compare_digest over UTF-8 bytes) used everywhere. [FIXED #250, 32bce1e + review rounds]
4. LOW — mermaid securityLevel not pinned (ui.jsx initialize()); v12 defaults to strict but the guarantee should not rest on a library default. Fix: explicit securityLevel: 'strict'. [FIXED #251, 479fcc4]

Accepted trade-off (no ticket): token in query param for EventSource; verified absent from server.log; loopback-only.

False positives verified and closed: config.py ShellConfig kwarg collision; roadmap.py/db.py/projectnotes.py SQL identifiers code-controlled/regex-validated with parameterized values; langs.py importlib internal mapping; server.py Host-check is the DNS-rebinding/CSRF defense itself; insecure-websocket loopback-by-design; restart.py urlopen hardcoded loopback; 78 LOW bandit agent-idiom findings.

pip-audit gap closed: ran via `uv run --with pip-audit pip-audit` (finding 1b).

## R67 — Chat autoscroll hijacks the view during runs; input box not resizable
**Status:** done

User report (post-R65 "resize the chat window" work): while a chat runs, every activity in the chat window forces the view to the bottom - the user is pinned seeing only the bottom of the conversation and cannot hold an earlier position to read. What the user actually wanted: resize the input textarea so they can see more of their own text while composing.

Findings (probe, 2026-10-26): the document never scrolls (docH == viewport, dock root exactly 100vh) - the moving thing is the chat's own messages scroller. `Chat.jsx` called `bottomRef.scrollIntoView({behavior:'smooth'})` on EVERY `messages` change (every streaming delta), unconditionally - the classic sticky-autoscroll-without-user-override bug. Fix: scroll the chat's own scroller directly (never `scrollIntoView`, which can walk ancestors), and only when the user is already at the bottom (stick-to-bottom pattern; resume when they return to bottom; reset on session switch). Plus: make the Prompt textarea vertically resizable (native `resize-y`, bounded max height).

Adjacent finding logged, not fixed here: `streaming` state leaks across session switches (a live run in session A disables the prompt and shows Stop in fresh session B until A's SSE closes).

Follow-up (2026-10-26, user report after #254 shipped): "still a massive scroll bar on the right hand side." Probe (.scratch/probe_chat_scrollbar.py): the document still never scrolls - the chat scroller sits flush at the viewport's right edge and was the app's only scrollbar with no styling, so Windows Chrome drew its classic ~17px light-grey slab against the dark shell. Fix: one app-wide rule in `index.css` `@layer base` - `scrollbar-width: thin` plus `scrollbar-color` tinted from tokens (muted foreground @ 55%, transparent track), both themes. Verified from the live-served bundle (computed `scrollbarWidth: thin`, thumb `#a9a39e/0.55`); no server bounce needed - `StaticFiles` serves dist from disk, hard-refresh picks it up.

Follow-up (2026-10-27, #260 done at 5944893 + e7a0f12): the *window-level* scrollbar the user kept reporting after the above. docScroll 1704 vs 911 with zero painted offenders; a hide-one-child binary search through the user's console isolated the dockview split-view, and a poisoned-localStorage repro proved dockview re-fits grid sizes on restore but honors `floatingGroups[].position` verbatim - a floating panel saved from a taller window leaks its off-container box into document scroll. Fix: clampFloatingGroups (all four AnchoredBox corner forms, verified against the vendored dockview-core typings) on every restore - boot AND user-preset apply (post-push review caught the second entry point) - plus an `overflow-hidden` belt on the dock wrapper. The user's existing poisoned localStorage self-heals on next restore+save. Probes red->green (.scratch/probe_dock_phantom.py, probe_floating_visible.py); vitest 184/184. User confirmed the fix works in their tab.

Complete: both halves of the umbrella shipped - sticky autoscroll + textarea resize in #254 (42587fb, Prompt.jsx `resize-y` min 3.25rem max 16rem), the Explorer-walk stall in #255, thin theme-tinted scrollbars, sidebar height bound in #259, planning live-reflect in #256 (R68), and the phantom window scrollbar in #260. All five tickets closed; umbrella closed with them.

User report (post-R65 "resize the chat window" work): while a chat runs, every activity in the chat window forces the view to the bottom - the user is pinned seeing only the bottom of the conversation and cannot hold an earlier position to read. What the user actually wanted: resize the input textarea so they can see more of their own text while composing.

Findings (probe, 2026-10-26): the document never scrolls (docH == viewport, dock root exactly 100vh) - the moving thing is the chat's own messages scroller. `Chat.jsx` calls `bottomRef.scrollIntoView({behavior:'smooth'})` on EVERY `messages` change (every streaming delta), unconditionally - the classic sticky-autoscroll-without-user-override bug. Fix: scroll the chat's own scroller directly (never `scrollIntoView`, which can walk ancestors), and only when the user is already at the bottom (stick-to-bottom pattern; resume when they return to bottom; reset on session switch). Plus: make the Prompt textarea vertically resizable (native `resize-y`, bounded max height).

Adjacent finding logged, not fixed here: `streaming` state leaks across session switches (a live run in session A disables the prompt and shows Stop in fresh session B until A's SSE closes).

Follow-up (2026-10-26, user report after #254 shipped): "still a massive scroll bar on the right hand side." Probe (.scratch/probe_chat_scrollbar.py): the document still never scrolls - the chat scroller sits flush at the viewport's right edge and was the app's only scrollbar with no styling, so Windows Chrome drew its classic ~17px light-grey slab against the dark shell. Fix: one app-wide rule in `index.css` `@layer base` - `scrollbar-width: thin` plus `scrollbar-color` tinted from tokens (muted foreground @ 55%, transparent track), both themes. Verified from the live-served bundle (computed `scrollbarWidth: thin`, thumb `#a9a39e/0.55`); no server bounce needed - `StaticFiles` serves dist from disk, hard-refresh picks it up.

Follow-up (2026-10-27, #260 done at 5944893): the *window-level* scrollbar the user kept reporting after the above. docScroll 1704 vs 911 with zero painted offenders; a hide-one-child binary search through the user's console isolated the dockview split-view, and a poisoned-localStorage repro proved dockview re-fits grid sizes on restore but honors `floatingGroups[].position` verbatim - a floating panel saved from a taller window leaks its off-container box into document scroll. Fix: clampFloatingGroups (all four AnchoredBox corner forms, verified against the vendored dockview-core typings) on every restore - boot AND user-preset apply (post-push review caught the second entry point) - plus an `overflow-hidden` belt on the dock wrapper. The user's existing poisoned localStorage self-heals on next restore+save. Probes red->green (.scratch/probe_dock_phantom.py, probe_floating_visible.py); vitest 184/184. Remaining in R67: the input textarea is still not resizable.

User report (post-R65 "resize the chat window" work): while a chat runs, every activity in the chat window forces the view to the bottom — the user is pinned seeing only the bottom of the conversation and cannot hold an earlier position to read. What the user actually wanted: resize the input textarea so they can see more of their own text while composing.

Findings (probe, 2026-10-26): the document never scrolls (docH == viewport, dock root exactly 100vh) — the moving thing is the chat's own messages scroller. `Chat.jsx` calls `bottomRef.scrollIntoView({behavior:'smooth'})` on EVERY `messages` change (every streaming delta), unconditionally — the classic sticky-autoscroll-without-user-override bug. Fix: scroll the chat's own scroller directly (never `scrollIntoView`, which can walk ancestors), and only when the user is already at the bottom (stick-to-bottom pattern; resume when they return to bottom; reset on session switch). Plus: make the Prompt textarea vertically resizable (native `resize-y`, bounded max height).

Adjacent finding logged, not fixed here: `streaming` state leaks across session switches (a live run in session A disables the prompt and shows Stop in fresh session B until A's SSE closes).

Follow-up (2026-10-26, user report after #254 shipped): "still a massive scroll bar on the right hand side." Probe (.scratch/probe_chat_scrollbar.py): the document still never scrolls — the chat scroller sits flush at the viewport's right edge and was the app's only scrollbar with no styling, so Windows Chrome drew its classic ~17px light-grey slab against the dark shell. Fix: one app-wide rule in `index.css` `@layer base` — `scrollbar-width: thin` plus `scrollbar-color` tinted from tokens (muted foreground @ 55%, transparent track), both themes. Verified from the live-served bundle (computed `scrollbarWidth: thin`, thumb `#a9a39e/0.55`); no server bounce needed — `StaticFiles` serves dist from disk, hard-refresh picks it up.

## R68 — Planning panel reflects agent-created tickets live
**Status:** done

The Planning dock panel fetches planning data exactly once per workdir change; tickets/roadmap items created by the agent mid-run (create_ticket / create_roadmap_item tools) never appear until the user re-selects the project. The GitHub mirror of those same creations IS visible (gh subprocess + issue on github.com), which reads as "logged on GitHub but not locally" — the local write is real but the visible tickets list never refreshes.

Rule (user, 2026-10-27): local planning writes must ALWAYS reflect in the visible tickets.

Fix: migrate the Planning panel onto the R59 P2 visibility-gated data store (sessionData) as a workdir-keyed `planning` topic — polled every 2s while the panel is visible, paused hidden, errors keep last data (#231/#233 semantics), mutations refresh out-of-band via store.refresh(). This retires the last fetch-once dock panel instead of adding a new per-tab poll, per the P2 architecture.

## R69 — Agent-driven editor reveal: "show me where" loads + highlights code; clickable citations in chat
**Status:** done

The agent answers "where is X done?" with file:line citations in prose, but prose makes the user go find the file themselves — nothing loads the cited code into the editor. Impact: every "show me where" answer costs a manual file hunt, and the IDE editor sits unused during comprehension. Desired behaviour: the agent calls reveal_code(path, start_line, end_line) and the editor panel opens the file scrolled to and highlighting the cited lines; chat replies render path:line / path:start-end citations as clickable reveal links (covering replayed history too). Shipped in 95231f7; post-push review hardening in the follow-up commit (pure dispatch, single decoration collection, shared normalizeRange, counter nonce, css byte repair).

## R70 — User manual overhaul — quickstart, screen tour, panel reference, configuration cookbook
**Status:** done

Problem: docs/USER-MANUAL.md is reference-shaped — one line per panel, config keys without worked examples, no walkthrough. A new user cannot learn what each screen is for or how to configure a provider from it.

Impact: onboarding cost; the manual undersells a mature 18-panel UI and a flexible provider system.

Behaviour: split into docs/manual/ pages with docs/USER-MANUAL.md as the index — quickstart walkthrough up front (new users), panel-by-panel screen tour, daily workflows, configuration cookbook with full worked config.toml examples (native provider, coding-plan endpoint, custom OpenAI-compatible), extending (MCP/skills/directives), reference (security, troubleshooting, file layout). Text-only, no screenshots (user decision). Every claim code-checked before it ships.

## R71 — Executed kickoff prompts — first-turn orientation (takeover + greenfield)
**Status:** done

Problem: deployed agents skip the development pipeline (plan → ticket → gates → review) because those rules live in passive system-instruction text that models skim mid-task.

Design (decided with user):
- Kickoff prompts are EXECUTED inside a session's first turn, not injected as more passive instructions.
- Two variants: takeover of an existing codebase (orient: HANDOFF/ROADMAP/CONTEXT, conventions, pipeline contract re-anchor) and greenfield new project (interview the user via ask_user before scaffolding).
- Fires on every new session's first turn (history empty), per user decision.
- Bundled defaults in src/codingdude/prompts/kickoff-{existing,new}.md; overridable per project via .codingdude.toml [kickoff], per user decision.

Reuse targets: onboarding.py (detect_conventions, onboarding_needed), load_prompt/build_run_prompt, load_project_config, trace events (mirror boot_event onboarding flag).

## R72 — Worker-death forensics + extraction endpoint parity
**Status:** done

Two live incidents (15:14/15:16 worker pre-boot deaths; 400 on every run-end memory extraction) exposed two seams: (1) worker stderr was never captured server-side, so trampoline-stage deaths left zero evidence and the synthesized RUN_ERROR was generic; (2) worker.py resolved the extraction slot without config.models.fallback_base_url, so coding-plan-only keys hit the standard Z.ai endpoint and 400'd every run end. Tickets: #264 stderr capture + actionable RUN_ERROR; #265 extraction-slot endpoint parity.

## R73 — GitHub contribution strategy — branch model, CI, triage, releases
**Status:** done

Audience: human

Design + document the GitHub strategy: branch model (protected main, PRs for everyone incl. agent), CI policy (required test+frontend, advisory bench), issues/triage, release runbook (semver, CHANGELOG per merge, tags), security intake, go-public gating. Decisions: private now/public later; PRs for everyone; formal releases.

## R74 — binary purge from git + README structured-AI-coding positioning
**Status:** done

Remove tools/github-mcp/github-mcp-server.exe (26MB) from HEAD and all history; setup-codingdude.bat switches to downloading from github/github-mcp-server releases. Reposition README around structured AI coding (Cyberflex stays legal entity, CodingDude stays product). History rewrite rewrites ~167 commit SHAs (53fb4f5..HEAD); documented fallout: stale closed-by markers, PR squash SHA drift, Z: mirror resync, server bounce.

## R75 — Codegraph boot: sync instead of init when an index already exists
**Status:** done

Symptom: every session start prints "Already initialized in <dir> — use codegraph index/sync". Root cause (probe .scratch/probe_codegraph_sync.py): `codegraph init` no-ops on an existing index (0.15s, banner, index mtimes unchanged), while `codegraph sync` incrementally updates (0.61s after edit) and `codegraph index` rebuilds. codegraph_boot.py's stale self-heal (#203) and mid-run refresh (R14) both run init on an existing index — a no-op reported as success, so the graph stays stale and the banner repeats every session. Fix: sync when an index exists; init only when none; on sync failure fall back to full `index` rebuild.

## R76 — Cut per-run startup tax (repo_map walk + MCP pre-flight)
**Status:** done

Two fixes: (1) repo_map walk prunes skip-dirs during descent with an early budget break (4.2-4.5s -> 0.9-1.2s measured on this repo, bench x3); (2) MCP pre-flight verifies all servers concurrently and keeps healthy sessions entered so agent-enter skips a second initialize handshake on the same child process (fastmcp keeps one child alive; the double-spawn claim was falsified by probe, see code-design #284) (~13.4s -> ~2s); npx servers version-pinned (z_ai@0.1.6, chrome-devtools@1.12.0). DFS order can shift which files fill the signature-budget tail; the review pass added .venv*-prefix and plain-venv skipping via tools.skip_dir (R75/#255 class).

## R77 — Run-failure visibility — unblock arch_lint, truthful terminal delivery, O(limit) trace endpoint, clean RUN_ERROR hints
**Status:** done

External review of a DataReview session surfaced a synthesized error popup whose root cause is in the harness: arch_lint blocks the worker event loop (sync report() in an async tool, ~4x redundant scan) past uvicorn's 20s ws ping timeout; the dropped socket silently swallows the terminal event while the worker logs "delivered" and exits 0; the reaper then fabricates a RUN_ERROR padded with MCP startup noise from the stderr tail. Secondary: GET /sessions/{id}/trace reads the whole (hundreds-of-MB) trace file per call and the frontend calls it 3x per session load. Verified against this checkout: archlint.py:379-381/73-95/317-324, worker.py:286-309/404-484, server.py:182-249/1528-1539; measured report() 4.3s vs check() 0.8s on src/codingdude; 264MB live trace in this home; 3x WORKER_EXITED exit=0 terminal_seen=False in this home's server.log.

## R78 — run-path speed II: walker scope, trace append I/O, edit-event payload
**Status:** done

Second run-path speed pass, measured this session (probe: .scratch/probe_turn_costs.py). Three mechanical fixes, no semantics changes: (1) harness-owned .scratch/ enters the shared SKIP_DIRS walker rule — 1168 of 1519 walked files were scratch, costing 3.64s of tree-sitter parse per prompt and burning the repo_map char budget before src/; (2) append_trace_line reopens the trace fd per streamed event (316µs/event measured, ~4.4 min of loop-blocking across the biggest session) — reuse one O_APPEND fd per trace file; (3) EDIT_APPLIED carries full before/after file contents (~49KB avg, 160.5MB of a 269MB trace) — cap with head+tail marker. Killed by measurement: worker import (0.18s warm), history encode/decode (0.05s), walk itself (0.03s).

## R79 — trace delta coalescing (bounded-loss compact mode behind a toggle)
**Status:** done

Post-R78 decision (user-answered): the ~211MB/run streamed-delta bulk is no longer a latency lever (R78 made per-line writes 17.8µs), but the disk + line-count cost is addressable without breaking the replay contract. Design agreed with the user: (1) the trace must keep the ability to reconstruct in-flight model text after a crash (before any tool turn persists) — so deltas are COALESCED, not removed; (2) live SSE stays per-token raw (the UI's delta path is untouched); (3) `[trace] deltas = compact|full` toggle in config.toml, default compact. Compact mode coalesces adjacent same-type delta events (TEXT_MESSAGE_CONTENT / TOOL_CALL_ARGS) into one line per flush window (flush when the next delta would cross flush_bytes or the buffer age reaches flush_ms, checked at append time — no timer task); concatenating deltas still reconstructs text exactly, at chunk-level (not token-level) timing granularity. Eval contract (USER_PROMPT first), R77 O(limit) tail, #79/#289 atomic single-write append, and R31 run_id provenance all preserved.

## R80 — Long autonomous tasks with preserved integrity
**Status:** done

Umbrella for multi-hour/multi-step autonomous work that keeps CodingDude's integrity rails (claim evidence, gates, consent, review) intact. Grounded in reference/research/long-autonomous-tasks.md (Anthropic harness posts, cwc-long-running-agents primitives, LangGraph durability, Codex/Jules sandbox models, METR horizon data).

PRD #1 + tech design #2 logged. Autonomy is a per-run, opt-in long-run flag (operator chooses involvement level), never ambient config; the PRD carries a prominent operator-facing risk section (informed consent at run start).

Directions in scope:
1. Structural evidence gate — cannot mark a plan step done without fresh evidence; release blocked while drift is open.
2. Fresh-context evaluator — read-only delegate grades the diff against the ticket contract before work is presented; NEEDS_WORK findings become the next work item.
3. Sandboxed lane for long-run runs — container tier as the default when Docker is available; honest fallback reporting.
4. Step-level durable resume — a crashed run resumes at the last completed step via the execution-attempt lineage.
5. Operator kill-switch/steer files — AGENT_STOP / STEER.md checked at the tool-call boundary.
6. Long-run flag — per-run, opt-in involvement levels (`assisted` / `unattended`); risk digest surfaced and recorded at run start; default absent = today's interactive behavior.

Non-goal (process, not feature): institutionalized harness re-simplification after model upgrades — tracked as review checklist, not tickets.

Umbrella for multi-hour/multi-step autonomous work that keeps CodingDude's integrity rails (claim evidence, gates, consent, review) intact. Grounded in reference/research/long-autonomous-tasks.md (Anthropic harness posts, cwc-long-running-agents primitives, LangGraph durability, Codex/Jules sandbox models, METR horizon data).

Directions in scope (research doc §"Most actionable directions"):
1. Structural evidence gate — cannot mark a plan step done without fresh evidence; release blocked while drift is open.
2. Fresh-context evaluator — read-only delegate grades the diff against the ticket contract before work is presented; NEEDS_WORK findings become the next work item.
3. Sandboxed lane for unattended runs — container tier as the default when Docker is available for headless/--yolo work; honest fallback reporting.
4. Step-level durable resume — a crashed run resumes at the last completed step via the execution-attempt lineage.
5. Operator kill-switch/steer files — AGENT_STOP / STEER.md checked at the tool-call boundary for headless runs.
6. Graded autonomy dial — an 'assisted' mode between gated-interactive and --yolo (sandbox + evidence + evaluator; consent only for always-gated classes).

Non-goal (process, not feature): institutionalized harness re-simplification after model upgrades — tracked as review checklist, not tickets.

## R81 — Per-run model selection in the composer (model types per run)
**Status:** done

User finding: the composer model select exists (Prompt.jsx:151-164) but is slot-alias based (main/subagent/fallback/vision) — and with a single-provider config all slots resolve to the same model string, so the menu shows identical no-op entries. vision=null is silently dropped. There is NO way to pick an arbitrary model per run from the UI, even though the backend already accepts an arbitrary provider:model string on POST /runs (server → worker --model → _model_from_name → infer_model).

Frontend-essential per core directive #21: no ticket under this umbrella closes until the composer surface ships.

Scope: (1) composer model picker offers configured slots AND arbitrary provider:model entry (combobox/datalist pattern already proven in ModelsConfig.jsx); (2) stop the silent .catch(() => {}) on the /models fetch in App.jsx — a failed fetch must not silently remove the picker (disabled state with a readable message instead); (3) the resolved model actually sent rides the run (App.jsx startRun already resolves slot → name; keep honest labeling of what will be used); (4) optional small backend: /models could expose the function-registry lineup so real options are listed without typing.

## R82 — Post-run orchestration correctness (claims loop)
**Status:** done

Findings from the 2026-11-09 trace forensics (run mY5V_HxeMdk): post-RUN_FINISHED activity is the claims-verification phase working as designed, but four defects/gaps around it: (1) the drain bound cuts the claims-retry mid-flight and silently discards its verdict + gathered evidence (no CLAIMS_ADDRESSED/CLAIMS_UNVERIFIED ever lands); (2) post-run events are indistinguishable from live run activity in the trace (same run_id, no phase marker); (3) the audit's `git diff HEAD` gating fires every turn in repos that keep a deliberately dirty file; (4) the retry verifier runs with the run's full write-capable toolsets after the run is already terminal.

## R83 — Composer model picker regression — persisted pick locks the dropdown
**Status:** done

**Audience:** human

**Shipped:** real `<select>` picker whose highlight is derived from one classifier shared with resolveModelSend (#307, closed by 9ade27c; the classification cascade was deduplicated under #320).

**Symptom (user, since R81 fb54335):** only `fallback` is selectable in the composer's model picker; it appears permanently selected.

**Diagnosed (this session, probed):**
- Backend healthy: `/api/models` returns main/subagent/fallback/vision; live config.toml has all three set.
- App.jsx:79 restores `localStorage['cd-model']` at boot; App.jsx:125 persists every pick. A past pick pre-fills the input forever with no clear/reset affordance.
- Picker is a naked `<input list>` + datalist (Prompt.jsx:169–182); Chromium filters datalist suggestions against the current input value, so a pre-filled box only offers matching entries (mechanism suspected — native popup not capturable; symptom match exact).
- Probe: synthetic input event → React state → localStorage written (`persisted: 'fallback'` verified live).

**Direction:** replace with a real dropdown that always shows all slots + a visible "default (main)" reset; free-text `provider:model` stays as an explicit secondary mode. `resolveModelSend` (modelpick.ts) remains the single send contract.

## R84 — LLM configuration UX — guided config screen + provider catalog
**Status:** done

**Audience:** human

**Shipped:** guided config screen (Providers → Model lineup → Function staffing → Advanced), curated provider catalog with key-only setup + Custom escape hatch, Test-keys smoke (R84 wave; the smoke endpoint table is catalog-driven as of #320). Partial per review: per-slot lineup assignment ships as prefix-suggest free text, not a reachable-model picker — tracked as #321.

**User report:** the config screen is a "mush mash nightmare with no real guidance"; adding a provider is "way too complicated".

**Current state (verified):** ModelsConfig.jsx is a single 340-line scroll — lineup (main/subagent/fallback/base_url/vision/thinking/limits), 6 function profiles, provider key rows (key+base_url+env_var+clear+remove), a 4-input free-text add-provider row, test-keys, save/revert. No grouping, no guidance, no reachability signal.

**Assets that already exist:** KNOWN_PROVIDERS (deepseek, zai, openai, anthropic, google, github, groq, mistral, ollama, bedrock) in config.py; provider_env_var defaults; _LEGACY_SMOKE_URLS; verify_provider_keys smoke endpoint (Test keys); save_models merge-not-replace semantics.

**Direction:**
1. Provider catalog: pick from a curated list → only the API key is asked (base_url/env_var prefilled or not needed); "Custom OpenAI-compatible" remains the escape hatch.
2. Config screen restructured into guided sections: Providers → Lineup assignment (pick per slot from reachable models) → Function staffing → Advanced (limits/pricing). Copy explains what each section does; per-provider Test keys inline.

## R85 — Wireframes — elegant way to design screens and workflows
**Status:** done

**Audience:** human

**User report:** other than chat back-and-forth there is no elegant way to show how screens should be designed and how workflows connect them.

**Direction (needs a PRD before build):** agent-driven wireframing in the product — generate low-fidelity screen mockups as renderable artifacts plus an explicit flow view (screens + transitions between them), riding the existing artifacts system (choice cards / spec blocks / HTML render) so the user reviews and revises screens inline. Open questions: fidelity level, where wireframes live (Artifacts tab vs new surface), how flows are authored/edited, whether screens can graduate into implementation tickets.

## R86 — Platform tooling & doc hygiene (catch-all umbrella)
**Status:** done

Small tracked issues in codingdude's own tooling/docs that don't belong to feature umbrellas.

**Closed out (2026-11-15).** Both tickets filed under this umbrella are done:

- **#353** — the plan/step reviewer was budgeted from the diff alone, so on a clean tree it got the floor of 8 requests and refused before reading anything (R95/#349's defect at a second call site). Fixed under #353; budget now tracks plan steps as well as files.
- **#352** — `DESIGN_STATUSES` had no state meaning "shipped", the same misdescription #351 fixed for PRDs. Fixed under #352: `draft → approved → delivered → superseded`, one shared table-rebuild seam for both document types.

Carried out of scope under this umbrella and also closed: **R89** (its one recorded finding shipped as #334). Nothing is left open here; new tooling/doc hygiene issues get a fresh umbrella rather than reviving this one.

## R87 — Wireframes v2 — renderer quality + artifact surfacing in chat
**Status:** done

**Audience:** human

Live-use feedback on the R85 wireframes feature (first real pack emitted 2026-11-11): (1) emitted wireframes/HTML artifacts have zero chat presence — the only surface is the Artifacts dock panel, repeating the #189 bug class; (2) the renderer output "a kid with a crayon could have done better" — no proportions (grid auto-sizing), no widget affordances (widget vocab rendered as text tags), notes crammed inline, minimal flow map. Wave: DSL proportions, widget sketches, screen frames, flow map v2, chat card + View deep-link, visual-gate evidence.

## R88 — Wireframes View bug: sidebar-band docking + dock-wrapper auto-scroll
**Status:** done

**Audience:** human

User reports (post-bounce, current bundle): clicking View on a wireframe card makes the screen unusable — "little flat piece with no controls", content strip at top + black void below; refresh fixes.

Probed live 2026-11-13 on the user's exact saved layout (fresh browser, bundle v0.4.0+3404829, server 2c180d4):
- CLOSED path repro'd: `show:artifacts` with no editor picks `anyGridPanel` → nav (first in openIds) → Artifacts docks as a 305px band inside the sidebar column ("flat piece").
- After addPanel+setActive the dock wrapper (`min-h-0 flex-1 overflow-hidden`, scrollHeight ~1752 due to parked always-renderer overlays) auto-scrolls 475px → whole grid shifts up, black void below.
- Matches user's PhotoEvidence screenshot. Refresh resets scroll (+ saves corrupted layout within 400ms debounce in probe).
- OPEN path (Artifacts already a tab) is benign in probe: setActive only, geometry unchanged.

Fix plan: artifacts fallback prefers chat group via 'within' (never nav; 'below' reserved for editor); belt: wrapper overflow-hidden → overflow-clip so it can never scroll. TDD: flip the two #328 nav pins, add chat/trace/nav-only pins; live Playwright loop re-verification.

**Shipped** (squash-merged as `7634c0d`, PR #217 — the per-fix commits were rewritten away by that squash): the fallback
is extracted as `artifactsPlacement()` in frontend/src/workspace/commands.ts
(chat-group tab, nav excluded, 'below' reserved for the editor); the dock
wrapper belt uses `overflow-clip` (tagged `data-dock-wrapper`); the closed-path
probe lives in tools/ui_smoke.py as the `view_layout` step — pure
`_view_layout_failures()` driven by tests/test_ui_smoke_verdict.py, deterministic
`wait_for_function` predicates instead of fixed sleeps, crash detection keyed on
the `data-ui-crash` boundary attribute; the standalone loop script
tools/view_layout_loop.py is removed. Gate green 2026-11-13: wrapper
overflow=clip, scrollTop 0, Artifacts docked 1110px wide in the center column,
document scroll == the 1920x949 viewport. Known sibling gap filed separately
(#334): non-Artifacts `show:` keeps the historic nav-preferring fallback, so a
panel shown while the active panel is floating and no editor is open can join
the nav column — same band shape, ticketed rather than fixed here.

## R89 — R86 review findings carried out of scope
**Status:** done

**Audience:** human

Catch-all under R86 for review findings that are real but out of scope of the
ticket they were found on, filed so they are not lost. First entry: the
non-artifacts `show:` nav-preferring fallback (band-shape docking when the
active panel is floating/popped out and no editor is open) — surfaced by the
post-push review of `3df4f9d..7634c0d` (the R88 fix cycle's pre-squash range, rewritten by that squash) while verifying R88 #331's fix scope.

**Closed (2026-11-15) — the one recorded finding shipped as #334.** No entry was ever added after the first, and that first entry is exactly what **#334** ("show: non-artifacts panels keep the nav-preferring fallback — same band shape as #331 when the active panel is floating/popped out") fixed in `7901f28` — the squash commit on main. (Its pre-squash head was cited here
first and failed CI's `commit does not exist` check: a squash rewrites the commit, so a
fresh clone cannot resolve it.) Verified rather than assumed at closure: #334 is `done`, closed by that commit, and its body describes the same case (non-artifacts `show:` target, floating/popped-out active panel, no editor open → nav-preferring band shape).

So this umbrella held a single item, it landed, and nothing remains. New review findings get filed under the umbrella of the work that produced them — that is what #353/#352 did under R86 — rather than reopening this container.

## R90 — Reviewer repo access + ask_user payload hardening
**Status:** done

Two proven defects from the remote reviewer investigation, both fixed on this branch (PR #221): (1) the review seam constructed a tool-less reviewer whose prompt demanded reads/evidence — now gets the evaluator's read-only toolset + review.md instructions (#335); (2) malformed ask_user payloads (options as {multi:false} objects) crashed the UI with React #31 and dead-parked runs — validated at the tool boundary, normalized at the frontend pure seam, cards contained by a card-level boundary (#336). Gates: pytest 1197 passed/1 skipped, ruff, mypy, vitest 318/318, eslint, build.

Two proven defects from the remote reviewer investigation: (1) the review seam constructs a tool-less reviewer whose prompt demands reads/evidence (remote symptom: "I don't have the repository in this session"); (2) malformed ask_user payloads (options as {multi:false} objects) crash the UI with React #31 and dead-park runs (no ASK_USER_RESOLVED).

## R91 — pydantic-ai adoption: per-request compaction, prompt caching, cost accounting (deploy-time levers)
**Status:** done

From research 2026-11-13 (reference/research/pydantic-ecosystem.md, primary-source). Goal: make CodingDude runs faster and cheaper via upstream pydantic-ai levers instead of hand-rolled code.

Levers (ranked):
1. Per-request compaction — upstream ProcessHistory / before_model_request / harness TieredCompaction replaces our run-start-only maybe_compact (deepseek 400-class fix). Batched/trigger-based to protect prompt cache. Verify exact plain-Agent API on installed version first.
2. Prompt caching — Caching capability: 0.1x cache reads on our large static prefix (directives/AGENT.md/skills/tool catalog) from request #2; monitor cache_hit_ratio / WarnOnCacheBusts.
3. Real cost accounting — surface RequestUsage.cost (genai-prices) per run in worker/UI; UsageLimits(cost_limit, per_request_input_tokens_limit); prices.update_in_background().
4. Upgrade 2.66.0 → 2.68.0 — OutputTokenLimitExceeded+ModelFallback, service tiers, framing_announcement='when_needed', AskUser on deferred pipeline. Keep <3 pin (v3 TODOs exist, no milestone). Re-verify #253 retry seam after bump.
5. BatchModelRequests (~50%) for bench.py / evals offline work.
6. Optional: logfire 5.6.0 local OTLP observability ($0 via send_to_logfire=False + local backend); pydantic 2.14.3 / core 2.50.4 patch bump (check 2.14.2 extra='forbid' JSON change); pydantic-settings 2.16.3. Monty parked (no third-party packages → can't run our tool code).

Status notes: levers 1+2 adopted locally pre-deploy (user decision 2026-11-13), then shipped in #228; lever 2 made general in #338 — every agent carries a cache profile (run vs one-shot), retention/messages/provider-passthrough configurable. 3 partially — estimator exists but provider-reported cost unused.

---

**Closed (2026-11-15).** Every lever now has a recorded outcome; nothing is left dangling under this umbrella. Verified against the tree, not against the notes above (two of them were stale — see 3).

**1 — per-request compaction: done.** `run_pipeline` builds `ProcessHistory(_guard)` into the run's capabilities (`process_history` path, harness `WarnOnCacheBusts` alongside it), so compaction is mechanical, LLM-free and per-request rather than run-start-only.

**2 — prompt caching: done and general.** `agent_caps.py` applies the `Caching` capability with a `RUN` vs one-shot profile, so every agent carries a cache profile (#338), retention/messages/provider-passthrough configurable in `[models]`.

**3 — cost accounting: done; the note above was stale.** It said "estimator exists but provider-reported cost unused" — false since R94-B. `telemetry.run_usage_event` takes the provider's own figure first (`cost_source: 'provider'`), falls back to config pricing (`'pricing'`), and is explicit (`'unpriced'`) when neither exists; the run ledger and `RUN_USAGE` both carry it. `UsageLimits(cost_limit=…)` is real and enforced before the next request via one definition in `limits.py`, with a guard test that fails if any seam stops passing its limits (and the delegation slice composes with it). `per_request_input_tokens_limit` was superseded by the stronger pair actually shipped (`max_cost_usd` + `max_total_tokens`, R94-B).

**4 — 2.66 → 2.68: done.** Installed 2.68.0, `pyproject` pins `>=2.68.0,<3`, `pydantic-ai-harness` 0.68. The #253 retry seam was re-verified after the bump (it is what #253's unpin note records).

**5 — batch requests: not adopted; the lever's premise does not hold here.** Two verified reasons. (a) The named class does not exist in 2.68: `from pydantic_ai.models.batch import BatchModelRequests` raises `ImportError`; what the module exports is `Batch` / `BatchRequest` / `BatchResult` — "a handle to a submitted batch job", i.e. an asynchronous submit-then-poll API. (b) Our offline work is `bench.py`, which is **scripted by default** (`scripted_model_for` → `FunctionModel`, zero provider cost — so a discount on provider spend has nothing to discount) and whose `--live` mode is an interactive, one-task-at-a-time harness with immediate results, which a submitted job cannot serve without changing the harness's execution model. Revisit only if we ever add a genuinely offline bulk LLM job.

**6 — optional dependency refresh: declined, on purpose.** Installed vs the levers' targets: pydantic 2.14.1 (target 2.14.3), pydantic-settings 2.16.1 (target 2.16.3), logfire 5.3.0 (target 5.6.0). The observability half of this lever already shipped — R93-C wired local-OTLP tracing with `logfire>=5.3.0`, `send_to_logfire=False`, no token. What remains is patch-level: it requires re-syncing the venv that a running server is using, which is a deliberate manual step (`uv sync` mutates the live env; `uv run` does it implicitly), not something to slip into a documentation close-out. The `extra='forbid'` JSON change flagged above is the reason it stays a considered move rather than a bump — it needs its own read of the 2.14.2 release notes.

**Monty: still parked** for the original reason (no third-party packages → cannot run our tool code).

## R92 — Enforce pre-push code review as a hard gate
**Status:** done

Audience: agent

Human payoff: nothing reaches a human reviewer (or a user) unreviewed — pushes carry reviewed content by construction, and the "reviewer could not verify these claims" class of post-push embarrassment stops existing.

Problem: pre-push two-axis review is mandated (project notes #22, #25) but has no enforcement point. Verified in source today:
- `.git/hooks` empty, `core.hooksPath` unset — no git-level hook (since closed by #370's `.githooks/commit-msg`)
- `gates.bat` runs ruff/mypy/pytest only
- `git_push` (tools.py) has one precondition: user consent (`_gate('git push', always=True)`) — no review check
- the only "review" automation is a prose string appended to push output (tools.py:1377-1385), i.e. it fires *after* the irreversible act
- there is no review tool callable by the agent, so review is a multi-step manual ritual

Second, independent defect found: `_review_impl` (planning.py) reviews `git diff HEAD` — the unstaged working tree. After a commit that is empty, so a "review" of committed-but-unpushed work reviews nothing and returns CLEAN. It also swallows every exception as `''` = CLEAN. So the existing review seam structurally cannot review a branch, and its failure mode is a green verdict.

Enforcement: a recorded review keyed by the exact diff content is required before `git_push` will run; the record is written only by a tool that demands per-axis evidence (the #293 `update_execution_step` pattern). Post-push review remains a failsafe, scoped as note #22 says.

## R93 — Delegation budget integrity, pydantic-ai-harness adoption, OTel tracing
**Status:** done
Audience: agent — makes the agent cheaper and harder to run away with: delegated spend now counts against the run that caused it, oversized tool output is bounded at the source, and a failed run names its agent and request instead of arriving as a provider error string. The human payoff is a Budget Cap that actually holds and a run you can diagnose without guesswork.

## Why

Three gaps found while checking our run path against pydantic-ai's
[multi-agent applications guide](https://pydantic.dev/docs/ai/guides/multi-agent-applications/)
and its Deep-Agents section (the Harness).

**1. Delegation budget is invisible to the parent run.**
`delegate` (`src/codingdude/tools.py`) is a plain function tool with no
`RunContext` parameter at all, and calls `sub_agent.run(...)` without
`usage=`. The guide is explicit that a delegated run is its own run with its
own history *but should thread `ctx.usage` so its spend counts toward the
parent*; ours bills separately (`_bill`) yet the parent's `UsageLimits` never
sees it. A parent cannot be bounded over a tree it cannot see.
Separately, `operator_files_toolset` wraps only the main agent's toolsets
(`engine.py:887`), so `AGENT_STOP` is not observed while a delegation runs.

**2. `pydantic-ai-harness` ships capabilities we hand-built and are weaker at.**
`ToolOutputLimits` bounds oversized tool returns *at the source* — upstream of
our estimator, which is where the 1.2M-token request class originates.
`WarnOnCacheBusts` is the prompt-cache telemetry R91 deferred. Harness 0.68.0
pins `pydantic-ai-slim==2.68.0`; we are on 2.66.0.

**3. Zero observability.** `logfire` 5.3.0 is installed and nothing calls
`logfire.configure()`/`instrument_pydantic_ai()`; no agent carries `name=`.
A failed run arrives as a provider error string and we infer composition from
it. The guide's "Observing Multi-Agent Systems" section is unimplemented.

## Outcome
- One budget that spans the delegation tree; operator halt reaches inside a
  delegation; delegated spend appears in the parent's `result.usage`.
- Oversized tool returns bounded before they reach the window; cache-bust
  events observable.
- Local-OTLP traces with a span per agent, so failures name the agent and
  request instead of requiring inference.

## R94 — Run observability & spend governance — span attribution, a real cost ceiling, and a trace UI
**Status:** done

Audience: agent — the agent's own runs become diagnosable and its spend bounded. The human payoff is (a) a budget that refuses instead of narrating, and (b) finally being able to *see* which agent, model and tool burned the time and the tokens, instead of inferring it from a provider error string.

## Why

R93 shipped delegation budget integrity and local-OTLP tracing. Three follow-on gaps were confirmed in source while assessing pydantic-ai's multi-agent guide and OpenLIT:

1. **Every delegation collapses to one span name.** `tools.py:1335` hardcodes `name='delegate'`. Designer, coder and researcher delegations — which may each run a different model — are indistinguishable in any trace backend. No consumer can attribute latency or cost per function profile.
2. **There is no spend ceiling anywhere.** `UsageLimits` is constructed with `request_limit=` and nothing else at every seam (`delegation.py:172`, `evaluator.py:253`, `planning.py:272`, `run_pipeline.py:154`). `[delegation].max_cost_usd` exists but is **post-hoc** (`tools.py:1415-1421`): it appends "(note: delegation cost ... exceeded the configured cap)" *after* the money is already spent. Money has no per-run stop; `DelegatedSpend` is a receipt, not a gate.
3. **Traces are exported to a collector with no UI.** `config.py:1060` defaults `otlp_endpoint` to `http://127.0.0.1:4318` and `enabled: bool = False` (`config.py:1059`); `worker.py:591-593` calls `configure_tracing`. Nothing consumes the export, and the path has never been proven end-to-end by a test — a carried limit from R93.

## Scope

- R94-A (#345): per-delegate span names (precondition for any per-function attribution).
- R94-B (#346): a real spend/token ceiling at the usage seam.
- R94-C (#347): OpenLIT as a self-hosted OTLP receiver — config only, deliberately **not** its SDK.

## Explicitly out of scope

OpenLIT's `openlit.init()` SDK (competes with `logfire.instrument_pydantic_ai()` for the same hooks and the single global `TracerProvider`), its Evals (our evaluator is ticket-contract-aware and stronger), Guardrails, Vault, Prompt Hub (would move prompts out of the repo and break the `ONE_SHOT` cacheable-prefix design), and GPU monitoring (we do not self-host models). Rationale recorded per item in R94-C (#347).

## Inconsistency to close

Two cost numbers must never disagree. `DelegatedSpend` → `db.session_usage` is the authoritative spend figure and is what the Budget Cap reads. Any dashboard cost view is an independent estimate; it must be reconciled with, or explicitly subordinate to, the ledger — never presented as a second truth.

## R95 — Reviewer budget ceiling + stale review-path docs (R94 follow-ups)
**Status:** done

Follow-ups found by reading the code after R94-B #346 shipped the scaled reviewer budget.

**Why:** `review_request_limit` scales with changed files but caps at 40 — reached at 16 files. Reviewer cost is ~1 request per file (per-file read tools), so at ~38+ files the reads alone exhaust the budget and the reviewer returns the *same* "did not run" refusal R94-B was meant to remove, just with a bigger number in it. Our own branches sat at the cap: 19 files -> 46 (clamped 40), 33 files -> 74 (clamped 40). R94-B's own comment condemns "a budget that refuses before the work"; the ceiling reintroduced that class size-blind.

**Also:** three docstrings on the review path still describe pre-fix behaviour and would teach the next maintainer to restore it — `planning.review_diff_findings` ("working-tree diff"), `planning._run_review` ("or ''"), `engine.review` ("swallows failures and returns \"\""). The last one documents exactly the #266 bug class (a reviewer that never ran was indistinguishable from CLEAN).

**Scope:** the ceiling + its invariant test, and the five docstring sites (the three found first, plus `engine.review_diff` and `worker --review` help, found by sweeping). No new seam test: `tests/test_review_seam.py::test_reviewer_failure_is_not_reported_as_clean` already pins "a failed pass is never CLEAN" transitively through `engine.review`, so the gap was documentation only.

## R96 — Docs: planning lifecycle reference + landing-page currency
**Status:** done

The audit of the documentation surfaces (README, docs/manual, .github, CHANGELOG, CONTRIBUTING) against the R91–R95 capability set found one real gap and one stale surface.

**Gap.** The Planning panel reference (`docs/manual/panels.md`) is the natural home for the status vocabularies and named none of them — "Roadmap items, tickets, design decisions, PRDs and tech designs for the project, with status changes." The `delivered` state was added twice (#351 PRDs, #352 tech designs) precisely because `approved` and `delivered` mean different things, yet it was documented only in CHANGELOG. That semantic distinction is what the #351/#352 confusion was made of.

**Stale surface.** README was last touched at R91/R92 (`8af11d4`): its engine bullet said "a budget cap" where R94-B put a hard per-call ceiling at the usage seam, and the Planning bullet listed the five item types with no lifecycle. The GitHub About description carried a typo and no topics.

**Scope.** Documentation and repo metadata only — no behaviour change.

**Outcome (`fe65250`).** `docs/manual/panels.md` gained the status-ladder table for all five item types, with the `approved`/`delivered`/`superseded` and `active`/`delivered`/`sunset` distinctions stated and the canonical-store rule named. README's engine bullet now describes the R94-B ceiling (per `agent.run()`, not per run) and its observability section gained the R93/R94 span and OTLP surfaces; `workflows.md` links the ladders. GitHub About carries the corrected description and ten topics — live metadata, deliberately not in the tree. A sweep of every other doc found no second status list to contradict. Gates: 1416 passed / 1 skipped, ruff and mypy clean; CI `test` 10m12s, `frontend` 1m4s, `bench` 34s.

## R97 — Visual review of rendered artifacts — run the gate that was skipped
**Status:** done - 2026-11-16

Audience: human

**Resolution (2026-11-16) - the gate was run; 14 images were actually looked at**

The vision path is the repo's own, not the MCP server: DeepSeek `deepseek-flash`
accepts OpenAI-compatible `image_url` blocks, which is exactly the shape
`vision.py` already produces (`MEDIA_TYPES` -> `BinaryContent` ->
`build_run_prompt`, `vision.py:32-74`). `inspect_image` is wired in
`src/codingdude/plugins/__init__.py:192-196`, gated only on `ctx.vision_model` fed from
`config.models.vision` (`worker.py:200-208`). So `zai-vision` is redundant; the
standing answer is "vision through `models.vision`", and the only thing that was
missing at runtime was that one config line — now set (see the operator section
below).

The pass was executed with `vision.INSPECT_INSTRUCTIONS` + `build_run_prompt`
against `deepseek:deepseek-flash` (`.scratch/vision-probe.py`), because
`models.vision` was still unset when it ran - the tool itself was unreachable in
a live run at that moment. Verdicts, per image (the two `sample-*` files are
`.scratch/product-page/` artifacts, deliberately untracked; the rest are the
committed `docs/Screenshots/` captures):

| Image | Looked at | Verdict |
| --- | --- | --- |
| `sample-review.png` | yes | clean - no defects found; only a spacing preference in the footer |
| `sample-approval.png` | yes | 5 findings: metadata row space-separated with run-together gaps; secondary button borders too faint; salmon "Revert" out-shouts the primary action; no overflow affordance in the diff; tight vertical padding in the code header |
| `review.png` | yes | clean |
| `Reviews_And_Memory.png` | yes | clean |
| `Roadmap_2.png` | yes | clean |
| `WIREFRAM_1.png` | yes | clean |
| `costs.png` | yes | left-column labels clipped at the left edge; bottom table row clipped; tab close glyph flush against the label |
| `DIFF_APproval.png` | yes | `-` rows misalign by about one character against the `+` rows |
| `Editor_DIF_VS_HEAD.png` | yes | stray horizontal dividers cut across the editor; panel looks split; orphan glyph in the gutter; breadcrumb at near-unreadable contrast |
| `MAP.png` | yes | connector arrow stops short of the `add` node |
| `MAP_2.png` | yes | "Review changes" clipped; legend promises green/red reachability but every node renders neutral grey; native select breaks the theme; inconsistent dashed borders |
| `Trace.png` | yes | long checkpoint text hard-clipped with no wrap or ellipsis |
| `WaterFall.png` | yes | "Review changes" clipped by the top edge; file path clipped; "2" badge detached below its tab; selected row background stops short and its status shows a stray underline |
| `Roadmap_1.png` | yes | two rows (#R2, #R17) render without the right-aligned status control every other row has |

Eight defect images, six clean. The defects are tracked as R98 rather than
folded in here - this item was "run the gate", and the gate is run.

`sample-approval.png` is not an app screen, so R98 did not cover it. Looked at
again on 2026-12-29, two of its five findings stand: the border of "Approve all
matching" is faint, and the filled "Revert" competes with "Approve once". The
other three do not show in the current render: the metadata row has clear gaps,
no diff line overflows, and the code header has room. Fix the two before that
graphic is published; it is untracked and re-rendering it is out of scope here.

Operator config, written under explicit permission (2026-11-16):

1. `[models] vision = "deepseek:deepseek-flash"` is **set** in
   `~/.codingdude/config.toml` (backup `config.toml.bak-20261116`; file still
   LF, parses with `tomllib`). Verified end to end, not just parsed:
   `load_config()` reports the slot; `_resolve_worker_slots` returns a real
   `OpenAIChatModel`; and `plugins.build_all` emits a `FunctionToolset` whose
   `.tools` contains `inspect_image`.

   Then exercised for real, in a live run. Per-turn worker spawn is why no
   server bounce is needed: every run gets a fresh worker subprocess
   (`server.py:674`), which resolves `config.models.vision` at startup
   (`worker.py:200-208`), so a config edit takes effect on the next turn.
   Evidence, against the current provider key:

   - `inspect_image("docs/Screenshots/MAP_2.png")` - the shipped tool - returned
     5 findings, including the legend/node contradiction ("legend says green
     reachable, red dead code, but all three nodes render grey with dashed amber
     borders").
   - `vision-probe.py --terse MAP_2.png review.png` - the raw shipped prompt
     path - independently returned the same grey-node contradiction for
     `MAP_2.png`, and `NO DEFECTS VISIBLE` for `review.png`. Two different
     prompt shapes agree on the defect and the clean image stays clean, so the
     model is reading pixels rather than describing a screenshot in general.
   - The 4 extra `MAP_2` findings the tool added (unlabelled warning icons,
     solid vs dashed borders, select overlapping the canvas, arrowheads on the
     node border) are single-pass and uncorroborated; R98 carries them as
     candidates.
2. **Keys: rotation deferred by operator decision, still open.** The current
   `[providers]` values are byte-identical to the leaked pair, and the operator
   chose to keep using them until a bounce confirms the system still works, then
   rotate. Nothing in the vision path needs new keys - the calls above ran on
   the current ones. Rotating needs the provider dashboard; writing new values
   into the config is the agent's part whenever they arrive.
3. Playwright capture and a tracked home for `docs/Screenshots/` are now
   recorded in R98 - they are capture and policy questions, not part of
   "look at what we made".

**Context**

Rendered artifacts are being produced and shipped without anyone looking at them. Two product-page graphics and a twelve-file screenshot set exist today; all of them were checked mechanically and none was reviewed by eye.

What was checked mechanically (real, and it stays as the first line of defence):
- HTML structure, zero undefined/unused CSS variables, token hexes matching the design lock verbatim
- pixel colour counts and pairwise contrast arithmetic (fg 17.36:1, muted 7.82:1, success 10.29:1 — all AA/AAA)
- centring and clipping (content centred 720/720 and 460/460; no edge-clipped tokens)

What was **not** done: nobody *looked*. Mechanical checks cannot see a wrong-colour text run, a card that stacked badly, or a cropped eyebrow.

**Why the gap exists — measured, not assumed**

- `zai-vision` is a seeded MCP server (`~/.codingdude/mcp.json`, `Z_AI_API_KEY: ${ZAI_API_KEY:-}`), but the vision call made in-session returned an error instead of an analysis. The cause was **not** established, and an earlier quoted billing message ("HTTP 429 — Insufficient balance or no resource package") has been **withdrawn as unverifiable**.
- `ZAI_API_KEY` is absent from: the shell environment (length 0), the user-level environment variable, `~/.codingdude/.env` (file absent), `G:\pydantic\.env` (file absent). `~/.codingdude/config.toml` has no `api_key` line and no `[providers.zai]` section. So the `${ZAI_API_KEY:-}` substitution the MCP server depends on resolves to empty in every location checked — which makes a keyless failure at least as likely as the billing error.
- The renderer the visual gate wants is not installed: `node_modules\playwright` absent, `frontend\node_modules\playwright` absent, `frontend\node_modules\@playwright\test` absent.

**Risk if left open**

The graphics are content for the public site. Publishing them unreviewed makes an implicit claim — "this is what the product looks like" — that no model and no human has verified. A skipped visual gate must be visible here in the roadmap, not recorded in a chat note that scrolls away.

**Scope**

1. Establish a working vision path (documented key provisioning, or a local fallback), **or** a named human sign-off step — and state which one is the standing answer so this never silently degrades again.
2. Actually review the two sample graphics (`sample-review.png`, `sample-approval.png`) and the twelve `docs/Screenshots/*.png` captures (incl. `review.png`, `DIFF_APproval.png`, `Reviews_And_Memory.png`); record a per-image verdict.
3. Install the renderer the gate needs (Playwright) so `ss-verify` / `webapp-testing` can run against live UI, **or** record a decision that visual review is human-only by design.
4. Decide the tracked home for the untracked `docs/Screenshots/` set against R74's binary-purge policy — 12 PNGs, roughly 800 KB, currently one `git clean -fdx` from deletion.

**Not in scope**

Re-rendering or redesigning the graphics; the product page itself; changing the mechanical checks, which already pass and are not the problem.

**Delivery format**

A per-image verdict table (image → looked at Y/N → findings) committed beside the images, plus the recorded decision on the vision path and on renderer availability. "Looked at" means a model or a human described the image — an arithmetic contrast figure does not count and must not be recorded as sight.

## R98 — UI defects found by the first visual pass
**Status:** done

Audience: agent + human

**Problem**

The visual gate finally ran (R97, 2026-11-16) and it found real defects in eight of the twelve shipped screenshots. Mechanical checks could not have caught any of them, which is the point of the gate.

**Findings, by surface**

- Usage/costs (`costs.png`): left-column labels clipped at the left edge; bottom table row clipped by the viewport; tab close glyph flush against the tab label.
- Diff approval (`DIFF_APproval.png`): `-` rows misalign about one character against the `+` rows, so the compared text does not line up.
- Editor diff vs HEAD (`Editor_DIF_VS_HEAD.png`): stray horizontal dividers cut across the editor and make the panel look split; an orphan glyph floats in the left gutter; the file breadcrumb sits at near-unreadable contrast.
- Repo map (`MAP.png`): a connector arrow stops short of the `add` node, so the edge visually does not connect.
- Dead-code map (`MAP_2.png`): the legend promises green = reachable, red = dead, but every node renders neutral grey - the reachability colouring is not applied. This one is functional, not cosmetic. Also: "Review changes" clipped at the right edge; a native select breaks the dark theme; dashed node borders rendered inconsistently.
- Trace (`Trace.png`): long checkpoint text hard-clipped with no wrap and no ellipsis.
- Waterfall (`WaterFall.png`): "Review changes" clipped by the top edge; file path clipped with no ellipsis; the "2" count badge is detached below its tab; the selected row's background stops short of its status label, which also shows a stray underline.
- Roadmap (`Roadmap_1.png`): two rows (#R2, #R17) render without the right-aligned status control that every other row has.

**Desired outcome**

Each finding either fixed or explicitly waived with a reason. The dead-code legend colouring is a bug (state says one thing, pixels another) and should be treated as such, not as polish.

**Verdicts (2026-11-20, HEAD `10fd463` plus the fix below)**

Measured, not re-read: `tools/ui_smoke.py --shots` walks every panel and writes
one screenshot each; four Playwright probes (`.scratch/probe355*.py`) open a
file, pick a control-flow function and read back computed styles and box
geometry; the vision model judged every changed surface.

- Usage/costs - not present. Vision pass on the live Cost panel: all four labels
  padded, the model table fully visible, tab glyphs spaced. A DOM sweep of the
  panel found 0 elements clipping content with neither ellipsis nor scroll.
- Diff `-`/`+` alignment - not present. Each row is one `whitespace-pre` line
  whose marker is its own first character: there is no separate gutter column to
  drift. Rendered on the shipped stylesheet the markers share column 0 and the
  context line sits one space in, which is correct.
- Editor - not present. Vision pass with a file open: no stray dividers, no
  orphan gutter glyph. The breadcrumb measures 10.61:1 (rgb(254,165,114) on
  rgb(6,3,1)) against AA's 4.5:1, so "near-unreadable" was a misread.
- Repo map arrow short of `add` - waived. The edge exists in the generated
  graph; the shortfall is Mermaid's own edge-endpoint geometry, outside this
  panel's markup.
- Dead-code map colouring - fixed, and its stated cause was wrong. The grey
  nodes are the call graph above, which is grey by design (dashed gold =
  orphan, and each carries a warning glyph); a picked function renders
  `fill: rgb(34,197,94)`. The defect was the hint's placement: it read as a
  legend for a graph it does not describe. It now names the picker, and a
  vision pass confirms the sentence, its position under the picker, and that
  nothing is clipped.
- Dead-code map, remaining three - not present or waived. "Review changes"
  measures top 4, bottom 23 inside a 28px strip, so it cannot clip; the picker
  computes rgb(15,12,9) on rgb(245,241,238), so it is themed; the dashed borders
  are the deliberate orphan class.
- Trace - not present. Live pass: long checkpoints wrap.
- Waterfall - not present. The layout those findings belong to is gone (no tab
  count badge, no in-panel "Review changes"); a DOM sweep found 0 clipped
  elements and labels ellipsize through `truncate`.
- Roadmap - not present. Vision pass on the live panel: every visible row
  carries a right-aligned status control.

Two premises below were wrong when this item was written:

- Playwright is installed (the python package with browsers, plus the frontend's
  own), so capture exists today: `tools/ui_smoke.py --shots <dir>` photographs
  the running app, one file per panel.
- The screenshots are tracked, not untracked: `git ls-files docs/Screenshots`
  lists 12 files, added in `db4a652`.

A green UI walk does not make a change to a data panel correct, so the copy fix
was verified by looking at the changed panel, not by the gate passing.

**Found while verifying (own ticket)** - `/sessions/{id}/diff` never returns: no
response after more than 180 seconds, so the Diff panel stays on "loading..." and
the live diff could not be photographed for the verdict above. The handler
(`src/codingdude/server.py:1024`) runs `git diff HEAD` under a 30s cap and then
`summarize()` plus `impact_graph()` with none.

**Second look (2026-12-29)**, in a separate copy of the app with a copy of the
real data: the walk opened all 21 panels with no page error and no 5xx, and the
chat, editor, call graph, control flow, cost, waterfall, trace, diff and planning
panels were each looked at. None of the findings above is back, and the live diff
now loads. Four new defects, all fixed:

- Chat: a wide code block ran out of its bubble and off the window. It scrolls
  inside the bubble now.
- Architecture map: it said "No source files yet" while it was still loading.
- Architecture map: it listed `.venv` and `node_modules` before leaving them out
  (22 s here with the structure list, now about 6 s), and stopped at 200 files,
  which dot folders used up before the project's own code.
- Architecture map: with that many files every box was a few pixels wide. Above
  40 files it shows folders with their file counts, at a readable size.

The two flaws R97 found in the approval card are fixed in the same change: Revert
is visible at rest, "Approve all matching" has a clear border, and a long command
wraps.

## R99 — Trace viewer: verify the documented collector instead of asserting it
**Status:** done

Audience: agent + operator

**Problem**

R94-C (#347) documented OpenLIT as the OTLP receiver for `[telemetry]`, then the same section admitted the gap in one line: *"Not yet verified: that OpenLIT's dashboard renders spans produced by logfire's pydantic-ai instrumentation… start the container and confirm before relying on it."* A manual that ships a `docker compose` block plus a confession that nobody ran it is a claim, not a capability. The wiring itself was tested (`test_a_span_reaches_a_real_otlp_collector` runs a loopback receiver and asserts the bytes arrive at `/v1/traces`) and that test names its own ceiling: it does not prove logfire instruments pydantic-ai, which needs a live model call, and it proves receipt, not that a real collector stores the spans and keeps their attributes.

The operator also flagged the cost of the check: OpenLIT needs Docker. CtrlSpice's `otel-desktop-viewer` ships the same idea as one executable.

**What was checked**

- Receivers: gRPC `4317`, HTTP `4318`; UI `:8000`. Our default `otlp_endpoint` is `http://127.0.0.1:4318` and `traces_url` appends `/v1/traces` — the same port, so no code and no config value changes. License Apache-2.0; Windows amd64 archive 38.1 MB (v0.7.0, 2026-11-07).
- End to end, through shipped code: telemetry enabled in memory (`TelemetryConfig` is frozen, so `dataclasses.replace`), `configure_tracing()` → `OTLPSpanExporter` at `http://127.0.0.1:4318/v1/traces`, then one real `deepseek-flash` request through `engine._model_from_name` + `pydantic_ai.Agent`.
- Read back from the viewer's own DuckDB (`otel-desktop-viewer query`): two spans, `invoke_agent agent` and `chat deepseek-flash`, with `gen_ai.*` attributes intact — 43 input / 12 output tokens, `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`, and logfire's `operation.cost` (2.73e-05).

**What shipped**

- `docs/manual/configuration.md`: the section is now "a local collector"; the desktop viewer is the verified option and OpenLIT the Docker alternative, with its own unverified mark kept honest.
- The span store is documented as sensitive — it carries prompts, outputs and instructions, which is the reason the export is local-only and off by default.
- `README.md` names the verified viewer; CHANGELOG records it.

**Not done, deliberately**

- OpenLIT still has not been run here, so its line stays "not yet verified" for our spans. Marking it verified by association would be the same defect in a new place.
- `[telemetry]` remains absent from the operator's `config.toml`: enabling tracing is consent-per-machine, and a probe must not flip it on for real runs.

**Outcome (`db4a652`).** The viewer was installed beside the repo, not inside it (`.scratch/otel/`, gitignored), and the probe drove the shipped seam: `load_config()` → `replace(cfg.telemetry, enabled=True)` → `configure_tracing()` returned **True** at `http://127.0.0.1:4318/v1/traces`, then `engine._model_from_name(cfg.models.main, …)` + `pydantic_ai.Agent` produced one real request (`deepseek-flash`, 43 in / 12 out, output `'OK'`). Read back from the viewer's own store, not from the exporter's log: `SELECT service_name, name, count(*) FROM spans` returned `invoke_agent agent` 1 and `chat deepseek-flash` 1, and a second query showed the attributes — `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`, `operation.cost` 2.73e-05.

Two things the evidence changed in the manual rather than confirming: the store was documented as a black box, and it is not one (it holds prompts, outputs and instructions, which is the argument for local-only export, now stated); and the "not yet verified" caveat had to be **narrowed, not deleted** — our spans are proven to render in one viewer, so leaving OpenLIT marked unverified is the honest state, while promoting it by association would repeat the original defect.

Gates: `ruff check src tests` exit 0 ("All checks passed!"), `mypy` exit 0 (83 source files). The claim-check test *does* assert documentation content — `tests/test_claim_check.py::test_living_documents_carry_no_unsupported_claims` runs `tools/claim_check.py` over the strict docs, `ROADMAP.md` included — so a markdown-only diff is not test-free: run `uv run pytest tests/test_claim_check.py -q` at minimum.

Correction (2026-11-18): this item first closed claiming "no test asserts documentation content ... so the suite was not re-run for a markdown-only diff". That was wrong, and it cost a red CI run: the same paragraph cited the installer path without its `src/codingdude/` prefix, and a slash-bearing path must resolve from the repository root, so the checker reported "line reference to a missing file". The line range was right; only the prefix was missing, and it is now present at the citation above.

Re-run after the fix, all from the repo root: `uv run pytest tests/test_claim_check.py -q` → 56 passed; `uv run ruff check src tests` → "All checks passed!"; `uv run mypy` → "Success: no issues found in 83 source files"; `uv run pytest -q` → 1416 passed, 1 skipped in 703.64s.

Correction recorded against this item's first draft, which is why the Problem paragraph now reads the way it does: it claimed "the whole `[telemetry]` path rested on the exporter's unit test alone". The wiring test above existed and says more than that; the honest gap was narrower — a live model call through logfire's instrumentation, and a real collector storing the result.

## R100 — Per-conversation OTel recording: chat-toggle, session attribution, in-app Traces panel
**Status:** done

**Why.** R93-C made OTel recording possible but only as a global, all-or-nothing switch in `~/.codingdude/config.toml`. Recording is expensive in bytes (each `chat` span carries ~70KB of input messages + ~43KB of instructions — a 20-minute session produced an 8.5MB WAL), so "record everything always" is not sustainable, and "record nothing" leaves no forensics. Two further gaps made the data unusable even when it existed:

- **No session attribution.** `gen_ai.conversation.id` is pydantic-ai's own UUID7 per run (its `Conversation.conversation_id` default factory), never the CodingDude session id, so no span could be tied to the conversation it came from.
- **No in-app reader.** Nothing under `src/codingdude/` reads the OTel store; `WaterfallPanel` is built from the JSONL event trace, not spans.

**What this delivers.**

1. `tracing.configure_tracing(config, *, enabled, session_id, run_id)` — tri-state override of the config default, plus `resource_attributes` (logfire 5.3.0's parameter name, verified) carrying `codingdude.session_id` / `codingdude.run_id` on every span.
2. `worker.py` `--telemetry` / `--no-telemetry` (absent = config decides), plumbed from `RunBody.telemetry` exactly as `yolo` is (`server.py:528` → `:645`). One worker process = one run, so per-conversation granularity is per turn by construction.
3. `src/codingdude/otel.py` — reads the store **only** through the running viewer's JSON-RPC (`POST /rpc`, method `query`, params `{sql, limit}`; `GET /openrpc.json` documents it). The DuckDB file is never opened directly: single-writer locking makes that unsafe next to the viewer, and the viewer's own guide says to reuse the running process.
4. `GET /api/sessions/{sid}/otel/spans` (compact projection — message bodies excluded) and `GET /api/telemetry/status` for the collector/viewer liveness dot.
5. Frontend: a `trace` checkbox beside `yolo` in the prompt settings row with a live/dead dot, and an `otel` panel grouping spans by `trace_id` with token and cost columns.

**Constraints recorded.** Never open `telemetry.duckdb` from the app; session ids are validated by allowlist regex before interpolation (the RPC takes raw SQL, so this is the injection boundary); `start_time` is UBIGINT nanoseconds above JS's `2^53`, so conversion to ISO happens in Python.

**Outcome.** Shipped, then hardened by three review rounds — every finding fixed and re-verified, none waived.

What the rounds caught:

- The switch was **seeded** from the global config default into `localStorage`, so turning recording on in `config.toml` never reached a browser that had once opened the composer. Unseeded now means "ask the server", and only a real click is persisted.
- An **unknown** status rendered as "on". It now renders as unknown, because a collector we cannot reach is not the same claim as a collector that is recording.
- The endpoints accepted an endpoint with an **unusable port**, so a typo made `/telemetry/status` report a dead collector instead of a bad value. `http://127.0.0.1:abc`, a port above 65535 and a malformed IPv6 host now fail at `validate_otlp_endpoint` with the reason; `http://box` still resolves to port 80.

Verification, from the repo root: `uv run ruff check src tests` → "All checks passed!"; `uv run mypy` → "Success: no issues found in 84 source files"; `uv run pytest -q` → 1482 passed, 1 skipped in 654.50s; `npx vitest run` in `frontend` → 32 files, 334 tests passed.

Live after a bounce, read off the running server rather than the source: `/health` reported the same short sha the served bundle bakes, so the footer's `ui` and `srv` halves agree; `GET /` returns `cache-control: no-cache` plus an ETag, and a re-request that matches the ETag gets 304 with the same header; the hashed asset returns `public, max-age=31536000, immutable`. The dirty-tree stamp was proven in both directions — with an untracked file present `gitSha()` returned the sha with a `-dirty` suffix, and on the clean tree the bare sha.

Recorded, not fixed (out of scope here): `tests/test_mcp.py::test_preflight_verifies_servers_concurrently` failed once in two full-suite runs on a loaded dev box, and passed in isolation, at file level, and under six CPU hogs. Its assertions are a 7-second wall-clock bound plus a healthy-server count, so it is load-sensitive rather than wrong; the failing run's assertion text was not captured, so which of the two fired is not known.

## R101 — CI jobs have no timeout — a wedged run costs hours instead of failing fast
**Status:** done · **Area:** CI / delivery · **Surfaced by:** PR #275 (run 44471486460)

Audience: agent

### Problem

No job in `.github/workflows/ci.yml` declared `timeout-minutes`, so GitHub's
6-hour default was the only ceiling. On PR #275 the `test` job stopped making
progress at 67% and emitted nothing further:

    06:26:02  ....[ 67%]
    07:44:31  ...............47 dots, then "##[error]The operation was canceled."

78 minutes of a required status check reporting nothing, with `mergeStateStatus:
BLOCKED` the whole time. The work was not at fault — the identical command run
locally, `uv run pytest -q`, gave 1487 passed / 1 skipped in 670.94s (exit 0),
and a re-run of the same job succeeded in 11m14s. A wedged runner is
indistinguishable from a hanging test until someone cancels the job to get its
partial log, and cancelling is the only way to learn which.

### Impact

- A required check can sit "pending" for hours; the merge gate is blocked by
  infrastructure silence rather than by a verdict. The failure mode has no
  visible owner and no automatic resolution.
- The only available diagnosis costs a cancelled run plus a full local
  reproduction (~11 min of the developer's own wall clock) to prove a negative.
- It compounds: `frontend` and `bench` share the same exposure, so any of the
  three can wedge the same way.

### Desired behaviour

Every job declares a `timeout-minutes` comfortably above its measured worst
case, so a wedge fails in bounded time and the operator can simply re-run. The
values are policy, not guesses, and the policy is written down where the CI
table already lives (`docs/GITHUB-STRATEGY.md`).

Measured on `windows-latest` before choosing the floors (PR #275 run history,
plus the local full suite):

| Job | Observed | Floor chosen |
| --- | --- | --- |
| `test` | 11m14s re-run; 10m12s and 7m40s in earlier green runs; 671s local suite | 30 min |
| `frontend` | 1m04s–1m22s | 15 min |
| `bench` | 31s–34s | 10 min |

### Not in scope

Investigating why that one runner wedged (runner-side, not reproducible here);
retry/auto-re-run machinery; moving any gate between jobs.

### No new test, deliberately

GitHub Actions is the parser: a malformed workflow shows up as a missing or
failing check on the very PR that changes it, so the YAML is validated by
running it. A Python test asserting the field exists would need PyYAML, which is
not a declared dependency here (present only transitively, importable but
unpinned) — adding a dependency to lint three YAML lines is the wrong trade. The
policy lives in the CI-policy table instead, where a maintainer adding a job
will read it.

### Verification

From the repo root, after the change: the workflow parses with PyYAML and every
job carries its timeout (`test` 30, `frontend` 15, `bench` 10, step counts 8/6/3
unchanged); `uv run ruff check src tests` → "All checks passed!"; `uv run mypy` →
"Success: no issues found in 84 source files"; `uv run pytest -q` → 1487 passed,
1 skipped in 717.23s; `tools/claim_check.py` exit 0 on `ROADMAP.md` and
`CHANGELOG.md`.

No commit sha is cited here on purpose. A branch sha dangles the moment the PR
is squash-merged, and this repo has already paid for that lesson once (R99 →
`db4a652`); the ticket `#366` records the squash commit instead, after the merge.

## R102 — The session ledger held two running totals and no gate — durable state drifted because I carried the value, not the path
**Status:** done

**What happened.** The scoring ledger was written every turn for four turns, then four turns passed with no entry. Reported total was -4.31; the file on disk said -2.072 and was last written 2026-11-18T16:00 with HEAD at 2026-11-19T11:49.

**Not "I forgot a fact".** The number survived context compaction intact — the summary carried "running total -4.31". What did not survive was the duty to append. A stale total is indistinguishable from a fresh one, so the preserved value aged while still reading as current.

**Four independently closable causes, verified on disk:**

1. **Untracked location.** `.scratch/scorecard.md` is ignored (`.gitignore:23`), so no gate can see it and it is one `git clean -fdx` from deletion. Known open note since R99.
2. **No freshness stamp.** No `As of:` line, no date on the total. Two days of drift looked like zero.
3. **Two running totals coexist.** `L41: RUNNING TOTAL: -1.322` was never removed when `L67: RUNNING TOTAL: -2.072` superseded it. The file contradicts itself; the first match wins for any `grep -m1` reader.
4. **No recompute gate.** `sum(entries) == total` is trivially checkable, and nothing checked it. The sibling comparison first written here was wrong on its strongest clause: the review record is content-addressed and `claim_check` guards docs (both true), but ticket closing shas are **not** ancestry-checked by any tool — `tools` holds only `claim_check.py` and `ui_smoke.py`, and the 260/260 audit was an ad-hoc query, since corrected. The ledger was the one hand-maintained number with no anchor at all.

**Root cause.** Durable state was recorded as a **value** (a number in prose) instead of a **path plus the obligation to recompute it**. A path cannot rot. A number rots silently, and the more confidently it is restated the longer it goes unnoticed. This is the same class as the `update_roadmap_item` insertion-duplication defect: the obsolete statement survives beside its own correction, and nothing detects the divergence.

**Outcome: cancelled, not built.** The scorecard was an experiment to measure memory drift, not a deliverable; its drift was the finding. Gating a retired instrument would also have been the wrong shape — a push-time check fires late, so four turns can pass before it reports staleness.
- Nothing was created: no tracked ledger document, no per-entry checker tool, no gates or CI line, no test. Ticket `#367` closed as cancelled.
- The generalisable part left the instrument and became a project rule (note 30): anchor or derive; obligations need a close action; recompute at report time.
- What survives is the finding: the total cited no path, sha, symbol or line, so `claim_check` — a citation gate — could never see it, and it was the only durable number here with no resolvable anchor.

**Impact.** None on code or gates: no tool, no doc move, no `gates.bat`/`ci.yml` line, no product surface. The retired ledger stays where it was, gitignored; this item exists so the root cause and its closure are durable instead of carried in memory.

## R103 — Human-in-the-loop repo map: floorplan behind a thin adapter (transparency for the cowork loop)
**Status:** done
**Source:** user decision — adopt `haydenschmitty/floorplan` as the HITL map, per the comparison against `tt-a1i/archify` and `Egonex-AI/Understand-Anything` (2026-11-20).

## Why
The cowork loop needs a surface the human can read without reading the diff. A rendered architecture map (hosts → nodes → files → routes, plus "what changed recently and why") gives the user transparency into what the agent did, and gives the agent a cheaper way to orient than re-deriving structure per turn.

## Probe evidence (measured 2026-11-20, this repo)
- clone in .scratch\floorplan-probe, checkout HEAD 94f81b4 = v0.11.0 (2026-11-16), MIT, **zero npm deps**.
- its scanner with --json --unattended: exit 0, **2.1 s**, 621 files / 848 import edges / 88 routes / 50 external packages / 60 hosts, a 537,456-byte scan.json; **0** of the 621 paths are under .venv, node_modules or .git; repo `git status` empty afterwards.
- its builder with --json --unattended: exit 0, 1.0 s, ok=true, 0 errors, 5 warnings, a 2,611,097-byte index.html and a 445,351-byte graph.json; 357 files with 109 unassigned (30.5%), the unassigned share being my hand-written architecture input's fault, reported per field as a machine receipt rather than an opinion.
- its Health panel reports 1 high finding, "unprotected-endpoint". **False positive**: 87 routed functions, 82 carry `Depends(authorize)`; the 5 without are login, auth_local, auth_check, run_events (a websocket) and health (public by design). Its heuristic cannot see FastAPI dependency injection.
- node footprint of floorplan's payload: **57 files / 2,969,661 B (2.9 MB)** at pin 94f81b4, dominated by a 1.6 MB elk bundle, a 188 KB viewer document, and two library modules of 178 KB and 139 KB. Licences: MIT (project) + EPL-2.0 (elkjs, which ships its own licence file) + OFL (two fonts). It is **vendored** at `vendor/floorplan` with `vendor/floorplan/CHECKSUMS.sha256` and `vendor/floorplan/VENDORED.md`; a test re-hashes every file, so the copy cannot drift from its stated pin in silence.
- its build **generates** the query CLI into the map output dir (21,784 B, from `vendor/floorplan/assets/query-cli.mjs`), beside a small viewer server; neither ships in the payload. So the query tool (#378) reads the generated file, and the adapter's required-script check stays at `vendor/floorplan/scripts/scan.mjs` plus `vendor/floorplan/scripts/build.mjs` - requiring a generated file at locate time would reject every fresh copy.

## Constraints found in our code
- The artifact seam is `emit_html` on `frontend/src/panels/dock/Artifacts.jsx`: the panel renders `<iframe sandbox="" srcDoc={...}>`. `sandbox=""` **blocks all scripts**, so the map's JS would never draw. Widening it for every html artifact would change the security posture of an already-shipped surface; the map needs its own kind.
- The built map is one 2.6 MB document (16 inline script tags, 2 style tags, no external asset references) plus the graph and three helper scripts it carries for its own server.

## Design (decisions)
1. **Subprocess behind an adapter**, not a re-implementation: `src/codingdude/floorplan.py` owns locate, run, validate and read. No node logic in Python. (Named after the tool because the existing `src/codingdude/repo_map.py` is a different thing: the budget-sized text map injected at session start.)
2. **The engine is the model floorplan expects.** floorplan never calls a model; a model writes three JSON inputs (the architecture document, per-node description files, and a recent-work card file). Our engine authors them from facts it already computes (structure, routes, pyproject, docstrings), so no analysis is duplicated.
3. **The map gets its own dock panel, not an artifact view.** It is a catalogue panel (`map`) with `renderer: 'always'`, so it stays mounted and switching tabs does not re-run the layout, and it is deliberately absent from `DEFAULT_PRESET` — reachable from the sidebar and the palette like graph/planning/notes, because a 2.6 MB page is not first-boot work. The page is served by `GET /sessions/{id}/map` from `<config home>/maps/<slug>-<hash8>/` — the build's `index.html`, or the exported `<map dir>/index.export.html` beside it when that copy is current (#381) — in the derived-state home (decision #107: derived state does not live in the user's repository, so a build cannot dirty the repo it maps) rather than carried as an artifact payload, which would re-serialize 2.6 MB on every artifacts poll. The frame declares `sandbox="allow-scripts"` and no `allow-same-origin`, so its scripts run on an opaque origin while the Artifacts viewer keeps `sandbox=""`; `frontend/src/map.test.ts` pins both halves, because "add allow-same-origin so a fetch works" is the regression that would otherwise land silently.
4. **Its generated query CLI becomes a read-only agent tool** (verb-based: overview, find, show, path). This is the half that makes the map useful to the agent, not only to the human.
5. **No model calls in floorplan's loop.** --unattended everywhere; nothing in the integration may reach a provider.
6. **Health findings are advisory, never verdicts** - the false positive above is the proof. They reach the agent as prompts to arbitrate, never the user as a fact.

## Decided (was the open question)
- **Vendored**, not path-resolved. A core surface cannot be absent by default, so the payload ships in `vendor/floorplan` pinned to upstream commit 94f81b4, with `vendor/floorplan/CHECKSUMS.sha256`, its licence files and `vendor/floorplan/VENDORED.md`; `floorplan_home()` resolves explicit > env > vendored, and `tests/test_floorplan.py` proves the vendored copy is what resolves with no configuration and that its checksums still describe it.

## Scope boundary
- **In:** the three JSON inputs authored by the engine (#376), scan and build execution (#375), the Map panel and its two routes (#377), the build trigger that makes a map reachable at all (#379), the query tool (#378), and the exported copy the frame is served, so floorplan's Ask bar is absent rather than permanently disabled (#381).
- **Out:** wiring floorplan's Ask bar to our engine - the bar is hidden, not answered: upstream's host seam (`#ask=host`, `viewer.html:641`) needs an answer renderer on our side, so it is a feature and not this fix; flows and blueprint editing; and its refresh orchestration.
- Node becomes a **runtime** dependency (v22 here; floorplan wants >= 18). It is already a build-time dependency for the frontend.

## Shipped so far
- #375: `src/codingdude/floorplan.py` — locate (explicit > env > vendored), scan, build, every call bounded with a readable timeout; `map_page()`/`map_graph()` are the one definition of where a build lands. 20 tests in `tests/test_floorplan.py`, including a real-node run against the vendored copy.
- #377: the `map` panel (`frontend/src/panels/dock/Map.jsx`), invoked from `frontend/src/workspace/catalogue.ts`, plus `GET /sessions/{id}/map` and `/map/state` in `server.py`. 6 tests in `tests/test_map_panel.py`, 5 in `frontend/src/map.test.ts`.
- #379: the trigger, without which the panel could only ever say "not built". `POST /sessions/{id}/map/build` runs scan then build into the map dir and answers with the receipt when the pair settles inside `MAP_SETTLE_BUDGET_S` (20 s, against a measured 3.1 s here) or 202 when it does not, with the outcome recorded at `<map dir>/build.json` so the polling panel can still explain a failure that finished after its request; the map panel's empty state gains a **Build map** button and shows the receipt verbatim; `map_build` gives the agent the same call before it points a human at the map; and `/map/state` now reports `available`/`detail`/`running`/`build`, so "node is not on PATH" is never rendered as "no map yet — expected <path>". One build at a time per workdir (`<map dir>/build.lock`, 409 on conflict), with a stale lock taken over rather than honoured — a lock no one releases would wedge the map for ever. `available()` is the single availability answer and the state route awaits it, so the panel's view and the adapter's precondition cannot disagree. Tests: 47 in `tests/test_floorplan.py`, 14 in `tests/test_map_panel.py`, 11 in `frontend/src/map.test.ts`. The ticket's ui_smoke acceptance line could not be satisfied as written: the walk's expected-panel list has 22 entries but it stopped after 17, at the first crashing panel, so the map was never opened and no walk result could say anything about this panel. That gap is ticket #380, and it was filed rather than claimed.
- #376: `src/codingdude/floorplan_inputs.py` authors the three files floorplan cannot derive, and `_build_pair` now runs scan → author → build. Authoring after the scan is the design, not the order: the scan is the file list the builder assigns, so every glob in `<map dir>/architecture.json` is a measurement, and `validate()` refuses to write a file whose path claims no included file — the builder only *warns* about that (`vendor/floorplan/scripts/build.mjs:236`), which is how the first probe shipped 5 such paths with 30.5% of files unassigned. Measured on this repo now: `errors` 0, `warnings` 0, `unassigned` 0 of 364 shown files, 13 tree chips and 20 external ones. The words are the code's own: a directory summary is its `__init__.py` docstring and is simply absent where there is none, a file description is its module docstring's first sentence (227 of 364), and a route gets one only when its handler has a docstring — none of server.py's do, so `<map dir>/descriptions/repo.json` carries no routes and says so by omission. `<map dir>/recent-work.json` lists the included files `git status` reports as changed, titled with the same chip label the board uses. 35 tests in `tests/test_floorplan_inputs.py`, including a real-node scan → author → build over a fixture repo.
- #378: `map_query(verb, query, kind)` wraps the generated `<map dir>/query.mjs` for overview, find, show and path, bounded like every other call and capped at `QUERY_MAX_CHARS` with the truncation announced. The two absences are separate answers: no graph means "build one first", a graph without its CLI means the payload changed shape. An unknown verb is answered from `QUERY_VERBS` without a subprocess, and the CLI's own `{"error": ...}` is handed back rather than dressed up as a crash. 8 tests in `tests/test_floorplan.py`, one of them against a real build.
- #380: two of the three findings were real and both were mine. The Memory-panel "crash" was `frontend/src/workspace/panels.jsx` importing the map component as `Map` while using `new Map()` for the structure list further down the same file, so that line constructed a React component with no arguments and threw "Cannot destructure property 'sessionId' of 'undefined'". The import is aliased now, and `frontend/src/map.test.ts` pins the class by scanning every module in `src` for an import binding that shadows a JavaScript built-in — eslint cannot: `no-undef` is satisfied because the name *is* defined, and `no-redeclare` with `builtinGlobals` covers the global scope, not a module's (both shapes probed). The third finding was wrong about the cause: the walk was authenticated (8 sessions, `tree_ready` true, Explorer 10,430 chars), and what it graded as a network failure was the designed boot 401 — now filtered from that list and still recorded in the raw one, as the file's docstring always promised. The walk also stopped at the first crashing panel, which is why the map was never opened: it now records the crash and carries on. Measured after the fix: exit 0, **22 of 22 panels walked**, `panel_drift` null, no crashed tab, Architecture map walked and visible.
- #381: the frame is served floorplan's own *exported* copy, written by `serve.mjs --export` - the code its Export button takes - after a successful build. `map_frame_page()` prefers `<map dir>/index.export.html` only when it is **strictly** newer than the build's page, so a rebuild whose copy failed, or whose copy tied on a coarse filesystem clock, shows the build page rather than the previous build while the panel says "built". The copy is published through a per-call uuid sidecar with `tools._replace_with_retry` (the frame may be holding the copy being replaced), and an empty copy is the same class of failure as a non-zero exit, so a truncated page is never served as the newer one; every failure is a warning beside the build's own, never a failed build. `health` is excluded on purpose: floorplan's heuristic reports a HIGH "unprotected-endpoint" on routes that do carry `Depends(authorize)`. Measured here: the copy costs 0.20s, is 2,651,445 B against the build's 2,655,620 B, and the Ask box that measures 700x127 `display:flex` in the build is 0x0 `display:none` in the copy. Tests: 10 in `tests/test_floorplan.py`, 1 in `tests/test_map_panel.py`.

## Outcome
The map is a capability of the checkout, not a configuration step: one `POST /sessions/{id}/map/build` (or `map_build`) scans, authors and builds the whole thing into `<config home>/maps/<slug>-<hash8>/`, and the agent can then answer "where does this live" from the same graph the human is reading (`map_query`). The panel's own title is `Architecture map` in `frontend/src/workspace/catalogue.ts`, matching the gate table and the frame's `title`, because "Map" beside "Graph" read as the call graph.

Known boundary, recorded rather than claimed: the walk that proved #380 opened the map panel against a server process whose loaded code predates the `/map` routes (0 of them in its `/openapi.json`), so that run proves the panel mounts, degrades and does not crash, not that it draws the map. The route-level rendering is proven by `tests/test_map_panel.py` and `frontend/src/map.test.ts` and needs a bounce to see end to end.

## Risks
- Young project (v0.11.0, ~53 open issues): pin the commit, never its main branch.
- Its scanner is heuristic - the false positive above is the proof. Any generated verdict needs arbitration before it reaches the user as fact.
- The built map document is 2.6 MB. It is served from disk rather than stored as an artifact, so the size hits neither the artifacts table nor a poll; the panel's state route reports the byte count so the cost is visible rather than assumed.

## R104 — Build stamp truthfulness: scope the dirty flag to the UI, and stop shipping a bundle that cannot match HEAD
**Status:** done

## Problem

The footer build stamp (`ui v0.4.0+<sha>-dirty <time>`) has two ways to misdescribe the running code. #364 fixed the third one (a bundle built from uncommitted code called itself a clean commit); these are what remains.

**1. The dirty flag is repo-wide, so it cannot mean "the UI differs from HEAD".**
`frontend/buildStamp.js:44` runs `git status --porcelain` with no path argument. Any uncommitted file anywhere — a `ROADMAP.md` bookkeeping edit, a test docstring, an unrelated `src/` change — stamps a byte-identical UI build `<sha>-dirty`. The flag answers "is the repo clean?", not "does this bundle match the commit it names?". Consequence seen 2026-11-22: the served footer read `ui v0.4.0+<rewritten-sha>-dirty` while the UI sources were untouched by the dirty work.

**2. Nothing ties the bundle to HEAD, so the stamp silently ages out.**
`frontend/dist` is gitignored and built on demand. There is no build step on `HEAD` change, so the served stamp keeps naming an old commit and an old timestamp until somebody remembers to rebuild. Measured: after a merge landed, `frontend/src` had 6 files newer than every `dist/assets` file; after an explicit rebuild, 0.

Together they make the stamp unreliable in both directions: it can cry dirty on a clean UI, and it can name a commit that is not the code being served.

## Evidence

- `frontend/buildStamp.js:44` — `status --porcelain`, no pathspec.
- `frontend/buildStamp.test.js:51-56` pins the wiring (that `status` is called at all), not its scope.
- 2026-11-22 rebuild on a clean tree at `5105c14`: stamp `5105c14`, `-dirty` absent, `GET /assets/Workspace-DU4QKQS5.js` 200 carrying `5105c14`, old asset 404. The previous bundle stamped the rewritten-away R103 branch commit as `-dirty`; that commit is reachable from no ref, so its sha is recorded in #382 rather than in this living document.

## Direction

- Scope defect 1: run `status --porcelain` restricted to the paths that actually feed the bundle (`frontend/src`, `frontend/*.js`, `frontend/*.json`), or derive dirty from a content hash of those inputs. Either way the flag must mean "this bundle's inputs differ from `<sha>`".
- Scope defect 2: either build as part of whatever lands a merge, or make the footer state its own staleness (compare embedded build time against the serving process's start/HEAD) rather than silently presenting an old stamp as current.

Out of scope: any change to what the stamp displays or where it renders.

## Precedent

#364 (closed, `6f74425`) — added the dirty check this item now has to scope. Reuse that seam; do not add a second stamp builder.

## Outcome

Both defects shipped with #382, merged in `9a2b195`.

- **Defect 1** — `BUNDLE_INPUT_PATHS` (frontend/buildStamp.js:46) lists what actually feeds the bundle: `src`, `public`, `index.html`, `vite.config.js`, `buildStamp.js`, `package.json`, `package-lock.json`, `tsconfig.json`. `gitStatus` pathspecs `status --porcelain` to that list with `cwd` pinned to the frontend directory (frontend/buildStamp.js:61-63), so `-dirty` means "this bundle's inputs differ from `<sha>`" and a bookkeeping edit elsewhere in the repo no longer stamps a byte-identical build dirty.
- **Defect 2** — the build writes a build-stamp.json sidecar beside `index.html` and `/health` reports `ui{sha, built_at, stale}` (src/codingdude/server.py:112), with `stale` from `_bundle_predates` (src/codingdude/server.py:100). A `None` answer when either side is the literal `unknown` keeps the field honest rather than guessing. The staleness is now a stated field instead of an aging sha presented as current.

Evidence, read from the running server this session: before a rebuild `/health` reported the previous merge's sha as `ui.sha` with `stale: true` against the newer running commit; after `npm run build` it reported the running commit with `stale: false`. At close-out it reports `sha 378f3da`, `built_at 2026-12-22T12:07:30.041Z`, `stale: false` against `git_sha 378f3da`.

Known limit, kept deliberately: `stale` compares the bundle's sha to HEAD, so a docs-only commit flips it even though the UI is unchanged — the merge of #344 did exactly that. If that noise matters, the fix is to compare against the newest commit touching `BUNDLE_INPUT_PATHS` rather than HEAD; no ticket is open for it.

## R105 — MCP servers spawn in the wrong project — every run is navigated against the harness
**Status:** done

**Problem.** Every MCP server CodingDude spawns inherits the *server's* cwd (the install checkout), because `load_merged_mcp_toolsets` hands pydantic-ai an entry with no `cwd` and pydantic-ai passes no `roots` (`MCPToolset(transport, id=name)`, mcp.py:2416). codegraph's MCP mode documents `-p, --path` as optional precisely because it expects `rootUri` from the client; with neither, it resolves its project from its own cwd — the harness. So a session working in any other project gets CodingDude's graph back, with no error and no hint that the answer belongs to another codebase.

Measured (probe: `.scratch/probe_cgbind2.py`, four spawn conditions, fixtures `alpha`/`beta` both indexed):

| condition | `boot_codegraph` (harness-only symbol) | fixture symbols |
|---|---|---|
| no `cwd`, no `-p` (today) | found — `src/codingdude/codegraph_boot.py:133` | invisible |
| `cwd=<project>` | not found | served |
| `-p <project>` | not found | served |

Real tree: with `cwd` set to protax the server returned protax's own modules (its FastAPI import sites) and no harness symbols.

**Second defect - found, then taken back out of scope.** `codegraph_boot` reads only `workdir/.codegraph`, so a workdir under an already-indexed parent looks un-indexed and boot `init`s a nested index there. I first treated that as the bug and made boot target the ancestor index instead; the pre-push review killed that change. codegraph resolves to the NEAREST index, so creating one in the workdir is precisely what makes the served index the project's own - the nested index is the fix, not the defect. Measured: `codegraph init` inside an indexed ancestor creates a nested index that is then the one served. Targeting the ancestor would instead run `sync` (and the full-rebuild fallback) on a tree the session does not own, and measure staleness from an ancestor's index mtimes while scanning only the workdir. Reverted; the four ancestor tests went with it. What stays open is only the disk cost of a second index when an ancestor is already indexed - no correctness defect, so it stays open deliberately rather than being fixed blind.

**Scope.** Bind the spawn (generic `cwd`, authored value wins, `url` entries untouched, display config unmodified) and prove it reaches the child process, not just the config JSON. The stale-index refresh keeps its workdir-only meaning: boot guarantees a workdir index exists, so the index it refreshes is the one codegraph will serve. Not in scope: `roots=` plumbing, and the CLI version (v1.5.0 installed, v1.6.7 available - a vendor upgrade is a separate decision).

## R106 — The compaction budget must see the whole request, not just the messages
**Status:** done

## Problem

`ContextManager` budgets history only. Every request also carries the system instructions and the tool schemas, and nothing counts them, so the guard that exists precisely to prevent provider context 400s can be blind to most of a small window.

Measured 2026-11-19 on a local `qwen3-8b` (`n_ctx` 24,576) run:

- request sent: **40,527** tokens against a **24,576** window → `exceed_context_size_error`, run died (exit 1), no fallback attempted
- instructions for this workdir: **11,603** tokens (46,328 chars, measured with the harness's own estimator)
- MCP servers were booted for that run (github, codegraph, chrome-devtools, zai-vision), so their tool schemas were in the same request — the remainder
- the guard stayed silent: history alone was under `compact_at` (19,660), so `needs_compaction` was false with the request already 65% past the window

Fixed overhead was therefore most of the window. On 24k the real working room was ~3.5k tokens.

## Scope

1. **Tracer (this wave):** subtract the measurable per-request overhead — instructions — from the budget used by `needs_compaction`, `mechanical_compact` and the per-request guard. Report the reserve in the trace so drift is visible.
2. **Remainder (open):** tool schemas are still unmeasured, and their size varies per run with which MCP servers boot. Until they are reserved, a window sized only for instructions can still overshoot. Configuration answer meanwhile: run the local model with MCP servers off.
3. **Recovery (open):** an `exceed_context_size_error` is recoverable — the provider states `n_prompt_tokens` and `n_ctx`, so the same history, trimmed, would fit. Today the run dies. A retry-with-trim on that error class is the safety net for the unmeasured remainder.

## Consistency notes

- `models.context_limit` must always equal the served `n_ctx`; a stale override makes the harness budget for a window the server does not have.
- `.scratch/models.ini` preset `coder-7b` stays at 24k until measured at 40k (recorded, not assumed).

## R107 — Memories never disappear: a background memory compactor with an agent recall skill
**Status:** done

## Problem

Compaction is a safety net that reclaims almost nothing, and what it does reclaim it destroys. Measured on a live session (98 messages, ~72k est tokens): `mechanical_compact` fires every request and reclaims ~0–1k, because the parts it may touch (`tool-return`, old `text`) are already exhausted. The bulk is `thinking` (27k, 37%), `tool-return` (21k, 29%), `user-prompt` (19k, 26%) — `thinking` and user prompts are never touched. A cleared part is a dead stub; the original is unrecoverable.

The only "background" seam today is the worker's post-run tail, and it is drained before the next prompt is assembled — it blocks; the worker is also a per-run subprocess that dies with the run.

## Direction

- **Two-tier memory**: keep the human-readable original forever and a maximally compressed machine-readable digest for the agent. Compaction becomes archival, not lossy; a stub carries the archive id.
- **Background compactor**: a server-side always-on loop (never on the request path), processing newest memory first and working backwards to older.
- **Both memory families**: conversation history (`thinking` and old parts) and `MemoryStore` entries (fact / solution).
- **Access is a skill + search, not an injected index**: a `memory-recall` skill and `recall` / `open_archive` tools. Constant prompt cost; context grows with need, not with memory size. The agent never forgets — it is simply not all in context.
- The in-request guard stays the safety net.

## References

- Tech design #9 — memory archive, data contract, alternatives.
- ADR #205 — retrieval on demand, never an injected index.
- ADR #206 — archival, never lossy: the original is retained.
- ADR #207 — the compactor is a server loop, not the worker.

## Note on #475

Ticket #475 (multi-subject indexing) was filed under this item while it ran but is not part of the Direction above, and it is still open — leaving it here would make this item's done status false. It therefore lives under R110, which is where the archive's recall quality is now tracked.

## R108 — Per-model thinking depth: forward the thinking level and clamp it to each model's accepted reasoning efforts
**Status:** done

The configured `thinking` level is only forwarded to models that `supports_thinking` recognizes (ZAI GLM / DeepSeek). Local OpenAI-compatible models (e.g. Bonsai) get the setting silently dropped, so `thinking = "medium"` is inert.

Bonsai accepts only `low`/`medium`/`xhigh` for reasoning_effort; the generic OpenAI profile maps the level 1:1, so `high`/`minimal`/`off` would 400. Fix: declare each known local model's accepted reasoning efforts, forward the `thinking` setting for those models, and pin the OpenAI profile so pydantic-ai clamps the level to the closest accepted one (high→xhigh, minimal→low, off→low).

## R109 — Compaction and archive: the valve reaches the whole budget, recall is indexed
**Status:** done

Shipped: the archive half landed under R107 (`MemoryArchiveStore`, the
background compactor, the `memory-recall` skill) and #474/#476 finished it —
old unsigned thinking is reclaimed rather than left in the pool, and archive
recall reads an FTS5 index over subject+digest instead of scanning every row.
The valve half (#477) now reaches the whole budget: an oversized OLD user
prompt is truncated (never the turn being served), the keep window escalates
until the history fits, a pass that reclaims nothing reports `cleared: 0`,
and a request with no room left is refused with its numbers
(`CONTEXT_OVER_BUDGET` + `ContextBudgetExhausted`) instead of going out with
`max_tokens` clamped to 1,024. Tier 2's "truncates from the tail" is the one
place this goal text is wrong: parts are stubbed/truncated in place and never
dropped, because tool-call/result pairing must survive history validation.
#488 closed the last rung of that valve: compaction now aims at the budget less
`COMPLETION_FLOOR_TOKENS` answer room, a room below that floor is refused with
its numbers rather than sent (`Model token limit (39) exceeded`), and the
request-scoped guard may drop whole old turn groups once every part is already
a stub. Details in `code-design.md` under `#488`.

## Compaction & Archive (R107-extension)

**Goal:** Move from reactive, lossy trimming to a proactive, multi-tiered memory system.

**Tier 1: The Archive (Proactive)**
- **Mechanism:** A background process (the "Trim Agent") identifies turn boundaries outside the 'Hot Cache' and moves them to a `MemoryArchiveStore`.
- **Compression:**
  - **Narration:** LLM-led summarization of reasoning chains into "Key Insights."
  - **Tools:** Collapse multi-step tool execution into a single "Success/Result" summary.
  - **Thinking:** Retain the 'what' (result) but discard the 'how' (process) unless flagged.
- **Retrieval:** A `memory-recall` skill allows the agent to search the Archive and inject relevant facts into the current prompt as needed, preserving the "context-free" nature of the history.

**Tier 2: The Valve (Reactive)**
- **Mechanism:** A real-time guard in `HistoryManager` that triggers a "Hard Trim" if the current request exceeds the `model_limit_for` (e.g., 128k).
- **Behavior:** Truncates history from the tail (oldest) or head (least relevant) until the payload fits, logging a `CONTEXT_TRIMMED` event.

**Key Design Rules:**
1. **No Deletion:** Memories are never deleted; they only transition from 'Hot' to 'Archived'.
2. **Traceability:** Every archived entry maintains a reference to its original 'Hot' turn ID.
3. **Lazy Retrieval:** Retrieval from the archive is agent-initiated; it does not auto-inject every turn, preserving the context budget.
4. **Audit Trail:** The `MemoryArchiveStore` must track the "Compaction Ratio" and "Lossy/Lossless" flags for each entry.

## R110 — Archive recall covers the original text (R107 follow-on)
**Status:** done

Shipped (#475): the archive FTS5 index now covers `subject`, `digest` AND `original`, with an in-place upgrade in `Database._migrate` for an index created at the old two-column shape (`_upgrade_memory_archive_fts`), and `MemoryArchiveStore.search` ranks over the original while still returning subject+digest only. Measured on a copy of the live archive: rows findable by their own rare original word 1/133 (0.8%) -> 133/133 (100.0%); FTS storage 0.98 MB -> 2.69 MB. No `memory_subjects` join table: under REQ-3 a deterministic extractor can only emit words already in the text. Tech design #11 rewritten to this design; details in code-design.md under `R110 #475`.

R107 shipped and is done: the archive, the background compactor, and the `memory-recall` skill with the `recall` / `open_archive` tools all exist. Ticket #475 was filed under it while that work ran, but R107's own Direction never covered it — this is recall *quality*, not the archive itself — so the ticket is re-parented here and R107's done status stays true.

## Problem

An archive row carries one `subject`, derived from the compacted text by `subject_of` (src/codingdude/memory_compactor.py:89). A turn about "deepseek 400 on a 128k window" is filed under one headline, and #476's FTS index searches exactly two columns — that subject and the digest (src/codingdude/db.py:269) — so the memory is only reachable by words that survived into those two fields.

Measured on the live archive (`.scratch/probe_archive_recall.py`, 4,457 rows): 1,530 rows (34.3%) carry a rare word (present in <=3 rows, 6+ chars) that is in `original` but in neither indexed field; mean 2.8 such words per row, median 0. Through the real `MemoryArchiveStore.search`, 1 of 133 sampled rows was findable by its own rare original word. `subject` does not distinguish rows either: 260 share `exit code: 0`, 35 share `exit code: 1`.

## Direction

Per tech design #11 (rewritten after the probe): widen the FTS index to `subject` + `digest` + `original` and let the ranking read the original too; the hits still return subject+digest only, so `open_archive` stays the single path to the original. No `memory_subjects` join table: under REQ-3 (LLM-free, deterministic extraction) a subject can only be a word already in the text, so the table is a strict subset of indexing the original, capped at ~10 labels, and it fixes none of the collided `exit code: 0` rows.

## Superseded direction, kept for the record

The original direction was a `memory_subjects` join table keyed on (archive_id, subject), `subject_of` returning several deterministic subjects with a cap, search accepting a list, and the `memory-recall` skill taking `subjects`. It was rejected on the probe above, before any code was written.

## R111 — Coding fleet — the generalist validates, the specialists work
**Status:** in-progress

**Source:** PRD #4 (active, 14 REQs) and tech design #8 (approved this session, signed off for build after the user answered PRD Q2).

**Tickets:** #478 (DE-1) → #479 (DE-2) → #481 (DE-4) → #482 (DE-5) → #483 (DE-6) → #484 (DE-7) → #485 (DE-8), plus #480 (DE-3, independent), #486 (DE-9) and #487 (DE-10) off #484.

## Problem

A `delegate(write=True)` call can edit a sandbox worktree today, but it returns its change as a diff in prose labelled *"proposed, not applied"*: no tool applies a patch, so the only integration path is retyping another agent's edit — expensive, and the easiest place to lose a hunk. Beyond that: no structured return, so "the subagent said the tests pass" is unfalsifiable; no partition or quote, so fan-out is unsafe and unpriced; nothing records which function profile actually produced work that survived review.

## Direction (tech design #8)

Four new modules under src/codingdude, each with one job — delegation_result (the return envelope), partition (disjoint partition + quote), apply (what a patch touches, whether it applies, how it reverses, the verdict), consolidation (ordered application, one gate per application, summary) — plus acceptance (gate command resolution, claim comparison) for the plumbing the professional tree will replace the policy of. None of the five exists yet; each ticket names the file it creates.

Tool surface grows by exactly two: `plan_fanout` and `delegate_many` (fan-out inside ONE tool call, so the quote, the partition check and the depth guard cannot be bypassed), plus `apply_delegation`. `delegate` keeps its schema and gains a fenced envelope in its return.

**Decisions taken for this item:** apply is gated once per Session then pattern-unlocked (ADR #211 — PRD Q2 answered); a collision is refused, never hand-merged (REQ-6); consolidation is graded by a fresh read-only grader, not by the agent that built it (REQ-9).

**PRD Q1, measured (#487):** the generalist's window survived the one fan-out that finished. Two of three did not finish in 15 minutes on the local model, where doing the work serially took under four. See "The fan-out probe" below.

## Sequence

Ten tracer-bullet tickets, in order: DE-1 envelope, DE-2 coding brief, DE-3 depth control, DE-4 partition + quote, DE-5 apply primitive, DE-6 acceptance, DE-7 consolidation, DE-8 consolidation grading, DE-9 outcomes + config, DE-10 the fan-out probe. DE-3 and DE-5 are independent of the envelope chain; DE-9 and DE-10 branch off DE-7.

## The fan-out probe (#487, 2026-12-29)

Three fan-out runs and one serial run. Only the first fan-out finished, so the
table is that run against the serial one: a data point, not an average. The work is
ticket #374 replayed from its starting commit (`8799569`): four files, one small
edit in each, no unit importing another. Model: local Gemma 4 12B for the
generalist, the children and the grader, thinking `low`, `max_parallel` 2.

| | Fan-out | Serial |
| --- | --- | --- |
| Generalist window, first request | 10,914 | 10,927 |
| Generalist window before the work | 35,483 | 40,872 |
| Generalist window right after the work | 36,958 (+1,475) | 51,124 (+10,252) |
| Generalist peak | 39,938 | 51,319 |
| Generalist requests | 13 | 31 |
| Input tokens, everyone | 900,443 | 1,112,810 |
| Output tokens, everyone | 32,508 | 5,072 |
| Wall time | 494 s | 200 s |
| Units right in the tree | 3 of 4 | 4 of 4 |

- **Quote against actual.** The quote said 958 tokens for the fan-out and 15,551
  serial. The generalist's window grew by 1,475, so as a price for the window it
  is the right order. The four children sent 516,617 input tokens between them,
  which the quote does not price at all.
- **Collisions:** 0. **Artifacts for the human:** 1.
- **Gate per application (PRD Q6):** 5.6 to 6.5 s with a targeted 43-test gate.
  This project's default gate is the whole suite, which takes minutes, once per
  unit.
- **`_make_venv` (PRD Q4):** 0.1 s per delegation. It is an empty venv: a child
  cannot run this project's tests in it.
- **The fourth unit** was correct work, refused. The generalist's one acceptance
  command was a `grep` for the old pattern over all four files, which exits 1
  exactly when the last file is done. Repaired: the gate alone judges each
  application. No complete fan-out has run on the repaired code, so the repair
  rests on its test.
- **The two repeats** were stopped at 15 minutes with children still working (in
  the third, 3 of 4 had come back). In both there is a stretch of four to five
  minutes in which the GPU was busy and no request completed, which fits one
  generation running until the 300 s client timeout. In the second the
  generalist also chose the whole test suite as every child's proof; in the third
  it named a test file that does not exist.
- **So**: with this model a fan-out of four small edits is slower and less
  reliable than serial. It buys context, not time. PRD REQ-7 and REQ-8 should be
  read with that in mind: the quote said `take` each time.

Command, run once per arm (`--arms fleet`, `--arms serial`) on a throwaway clone:

```
uv run python tools/fanout_probe.py --repo COPY --files src/codingdude/ast_tools.py \
  src/codingdude/callgraph.py src/codingdude/deadcode.py src/codingdude/structure.py \
  --task ticket.md --model magnitude:MODEL --base-url URL --out result.json
```

### The runs after the repairs (2026-12-29)

Same ticket, files and thinking setting, with the targeted 43-test gate. "Before"
is `6553fbd` (gone), a pre-squash branch commit whose tree no commit on main has;
the repairs landed on main as `1ea9004`. "After" has children running the gate,
their packages installed and answers that only repeat themselves cut off. One run
each unless noted.

| Run | Units landed | Code loads | Wall time | Model answering |
| --- | --- | --- | --- | --- |
| Gemma 4 12B, serial, before | 4 of 4 | no | 200 s | not measured |
| Gemma 4 12B, fan-out, before (3 runs) | 0 of 4 | unchanged | 512 s, 1,508 s, 930 s | 22% and 23% |
| Gemma 4 12B, fan-out, after | 4 of 4 | no | 595 s | 89% |
| Qwen4 35B-A3B, serial, before | 4 of 4 | no | 349 s | not measured |
| Qwen4 35B-A3B, fan-out, before | 4 of 4 | yes | 1,019 s, refused | 76% |
| Qwen4 35B-A3B, fan-out, after | 4 of 4 | yes | 432 s | 53% |
| Nemotron 3.5 Bolt E4B, fan-out, after | 2 of 4 | no | 164 s | 64% |
| Bonsai 2.5 27B, fan-out, after | 4 of 4 | yes, after 758 s | 1,500 s, time limit | 41% |

- **The ticket's own instructions break a fifth file.** `delegation.py` imports
  `SKIP_DIRS` from `ast_tools.py`. Neither serial run noticed, and "4 of 4" in the
  table above counts files, not working code. The targeted gate does not import
  that module. Qwen4's reviewer named it in both fan-outs and the generalist
  repaired it; Gemma's reviewer missed it.
- **The refused run** had landed everything. Trimming waited for 80% of the budget
  and the 32,768-token answer room ended the run at 73%; it now trims first.
- **Bonsai 2.5 27B ran on its own llama.cpp server with one slot**, so its two
  children took turns. The generalist then started the whole suite itself and
  the limit ended the run; it is now told to use the project's quick check.
  Ternary Bonsai 2 9B answered with gibberish in Magnitude and was not timed.
- **The Qwen4 "after" run had no packages in the children's environments**, so
  they installed test tools by hand: the 53% is from before that repair.
- **Thinking `low` is not the same setting on both.** Gemma offers off and high
  only and ran on high.

## Known limits

- The load check (`load_check.py`) reads names and imports without running them:
  it finds a missing import, not a wrong result.
- The quote decides on the generalist's window and shows the children's tokens and
  time beside it, from earlier subagents on that model. It can still say `take`
  for work that is faster done serially: the person sees both before approving.
- One answer of a child has a deadline (300 s, then one more try with thinking
  off), its whole run has none: only `max_requests` bounds many slow answers.
- The gate has no baseline: on a tree that is already red it blames the first
  change.
- A child's shell is confined by the approval policy, not by the file system.
- Plans and returned patches live in memory and do not survive a restart.
- With one local model server, children share it: `max_parallel` buys little.

**Not in scope:** the professional half (the closed tree's acceptance policy) — design #8 §4.4 fixes the vocabulary so it can be added without touching an open file (decision #200).

## R112 — The answer room: a thinking model gets the completion allowance it will spend
**Status:** done

## Problem

`Model token limit (25100) exceeded before any response was generated` (run
2bec7ce1fab441fb, 2026-12-25T06:56Z) — the third member of the context-wall
family (#477 clamped to 1024, #488 clamped to 39) and the first one that is
not about the prompt.

The request FITTED. The model was handed a `max_tokens` of 25,100 — our own
clamped room — and spent the whole of it thinking before producing a single
usable part. The numbers: `CONTEXT_MAX_TOKENS allowed=25100 room=25100`,
`CONTEXT_COMPACTED cleared=0 before=110336` (the ladder at its stub floor),
then the answer-room failure.

Three facts behind it:

1. **The answer floor was written for a model that answers immediately.** The
   floor is a flat 1,024 tokens. Measured on this model at
   `reasoning_effort=high`: 25,100 tokens of thinking and no answer. Its own
   endpoint advertises `top_provider.max_completion_tokens = 32768`, and
   nothing read that number.
2. **A spent answer room had no recovery.** #466's retry-with-trim keys on a
   provider refusal that states prompt/window (`context_overflow_from`).
   `OutputTokenLimitExceeded` states neither, so the run died where a trim
   would have made room.
3. **The fallback hid it.** `FallbackModel` was exempted from failing over on
   a prompt overflow (#466) but not on this shape, so a spent answer room
   escalated to a paid remote model: 29 consecutive local `400`s, each
   answered by DeepSeek, invisible to the operator.

## Direction

- The answer floor becomes the model's own completion allowance, measured at
  the boot probe (one `/models` read per slot, alongside the window).
- The spent-answer-room failure joins the retry-with-trim family: the history
  is reloaded, trimmed to the guard's own target (`history_target`), retried
  once.
- Both spent-window shapes stay on the model that spent them, and a failover
  that does happen is reported (`MODEL_FAILOVER`) instead of silent.

**Ticket:** #489. Follow-up #491: the floor was charged against the smallest
window in the chain rather than each member's own, refusing a gemma (262,144)
+ deepseek-flash (128,000) run both models had room for. Follow-up #492:
message count is its own axis — gemma's chat template walks the message list
quadratically and 400s past ~500 messages (the live session had 751), so the
history is folded to `MAX_HISTORY_MESSAGES` (200) by message count, not only
by tokens.

## R113 — A live copy that never runs the code under development
**Status:** done

## Problem

The running server imported the very tree the agent was editing. An edit in
progress that fails to import — `invalid syntax (db.py, line 263)`,
`name 'ContextManager' is not defined` — killed the running server, so every
mistake needed an external rescue: the thing that fixes the agent is the
thing the agent broke.

## Direction

Two complete checkouts of the same distro:

- the **development** tree: branches, gates, PRs; the session workdir.
- the **live** tree: a clone of `main` with its own `.venv` and its own
  `frontend/dist`, and the tree the server is started from.

The server resolves its code from the live tree and the agent's edits land in
the development tree, so a broken edit cannot take the server down. Promotion
is `git pull --ff-only` in the live tree (plus a frontend rebuild when the UI
changed) and a bounce.

**Ticket:** #490.

## R114 — Thinking is a per-role setting; `off` reserves nothing
**Status:** done

## Problem

Two defects that are one defect seen twice: a knob that decided for every role
at once.

1. `[models] thinking` was the fallback for every `[models.functions.<name>]`
   entry *and* the level the main agent ran at, so one global value silently
   overrode the per-role config, and no run could say which level it used.
2. `thinking_reaches()` tested `thinking is not None`, so `off` was
   indistinguishable from `high`: the context manager raised the answer floor
   to `chain_answer_floor` (8,192 measured live) while the run spent nothing on
   thinking — 7,168 tokens of history given away for nothing.

## Direction

- `main` joins the function registry as the session's own role (the one
  carve-out from the read-only delegation lock: it is the session, not a
  child), so thinking resolves from the role and nothing else.
- `[models] thinking` is retired and fails fast at load, naming the replacement.
- `resolve_function_config` no longer falls back to a global level; an unset
  role means the provider default.
- `thinking_reaches` collapses the level with `bool()`, so only a real level
  is charged an answer floor.
- A session's role is operator-chosen and persisted (`sessions.role`,
  `POST/GET /sessions/{id}/role`).
- The config panel drops the retired global select; an unset role reads
  `(provider default)`.

Design record: `code-design.md` (R114).

**Ticket:** #493.

## R115 — Windows process-tree kill in run_captured is not deterministic
**Status:** done

## Problem

`tests/test_run_captured.py` fails 2 of 8 on this machine, at both the merge base `19e79d3` and the merged `27599da` (measured: `uv run pytest -q tests/test_run_captured.py` → 2 failed, 6 passed):

- `test_run_captured_cancellation_kills_child` — `assert not any(_alive(p) for p in pids)` fails; the child is still alive after cancellation.
- `test_run_captured_timeout_kills_grandchild_tree`

The same file passed in the full-suite run minutes earlier (1949 passed, 1 skipped), so it is load/timing dependent, not a straight regression. It is pre-existing: the module under test is `run_captured` in `src/codingdude/tools.py`, and neither it nor the test has changed since R51/#213.

## Consequence

`uv run pytest -q` cannot be used as a green gate on a busy machine: the suite reports 1–2 failures unrelated to the change under test. A failure at the merge of R114 cost a full-suite re-run plus a worktree bisect to clear.

## Why it stays open

Out of scope for R114 (nothing in that diff touches run_captured), and the repair is a process-kill problem on Windows: the kill needs to cover the whole tree and be observable — the test asserts immediately after cancellation, so a kill that is asynchronous or partial shows as "alive". Needs diagnosis, not a guess.

## Diagnosis (#494)

The kill was complete in 128 of 128 measured runs; the test's liveness probe
misread exited processes whose handle was still open. Two real defects found on
the way (an unrecorded cancellation, an endless wait when `taskkill` fails) are
repaired. Design record: `code-design.md` (R115 #494).

## R116 — Three rules the fleet should keep itself: the tests a change touches, a stronger model after two failures, and a merge close-out
**Status:** open

**Tickets:** #496 (the tests that cover a change run after it), #497 (the stronger model after two failed tries), #498 (a merge close-out).

## Problem

Three rules are kept by hand today. Each has a ticket below, and each ticket names the test that proves it works.

- **The tests that cover a change are not run after the change.** `checks_block` in `src/codingdude/guidance.py` only tells the main agent to run them; a gate runs when a subagent's work is applied, and for this project that is `gates.bat`, the whole suite.
- **A model that answers wrongly keeps being asked.** `WithBackup` (a `FallbackModel`, `src/codingdude/engine.py`) fails over on an error or an unreachable endpoint, not on a red gate or wrong code. GitHub issue 388.
- **A merge leaves main red.** The squash rewrites the branch commits, so every citation of them in a living doc or on a closed ticket points at a commit that is not on main. Measured 2026-12-31: `ROADMAP.md` cited `6553fbd` (gone), a pre-squash branch commit whose tree no commit on main has, and `gates.bat` on main reported 1 failed, 2397 passed, 1 skipped.

## Consequence

Each rule costs a session: a red main found after the merge, a subagent's wrong change retried by the same model, and a suite that takes 21 minutes to stand in for the tests that cover the files actually edited.

## Scope

Tickets only. Nothing is built yet.

## R117 — Secrets never reach tool output
**Status:** open

**Scope:** A configured API key must never be printed by any tool output. Today redaction covers some surfaces; a config read can still echo a key from the project's config.toml providers section, and that is what this item closes.

**Tickets only.** Nothing is built yet.

## R118 — The remaining fleet work the user listed on 2026-12-31: a parallel suite, session copies and messages, the short route, a remembered green run, package briefs, per-ticket cost, splitting big files
**Status:** in_progress — a and b built on branch `codingdude/r116-503-499`; #506, #512, #513, #514 on branch `codingdude/r118-506-edit-read-gate`

**Built (2026-01-01, branch `codingdude/r118-506-edit-read-gate`):**

- **#512** `edit_file` keeps every line ending outside the edited lines, also in a mixed-ending file; new lines take the ending of the lines around them (`editmatch._restore_endings`, `adapt_newlines`, `anchor_ending`). Tests: `tests/test_editmatch.py`.
- **#513** `read_file(path, start_line=None, end_line=None)` returns the 1-based inclusive range, names the total line count and says what was omitted (range or byte cap). Tests: `tests/test_tools.py`.
- **#514** `gates.bat` with no arguments runs ruff, mypy and the covering tests of the changed files via the #496 check (`tools/gate_changed.py`); `gates.bat --full` runs the whole suite and `--full` keeps `-n` workers and the watchdog under options such as `-k` or `--lf`. Tests: `tests/test_gate_changed.py`, `tests/test_gate_pytest.py`, `tests/test_gates_parity.py`.
- **#506** a worktree or branch copy outside the project folder is refused naming the project folder; agent-created sandbox copies are removed on the run exit path (success, abort, error); a crash leftover is listed on the next start and removed with `worktree_remove(name)` in one call. Tests: `tests/test_worktrees.py`, `tests/test_delegate_branch.py`, `tests/test_sandbox.py`.
- **Project rule (user):** never run the full test suite on this PC — GitHub CI runs it once. Local gate is `gates.bat` with no arguments; `gates.bat --full` is not run here.

**Built (2027-01-02, branch `claude/project-thread-aml3oe`), not closed yet:**

- **#506** `remove_worktree` runs `git worktree prune` after the fallback file removal, before it deletes the branch. Tests: `tests/test_worktrees.py`.
- **#504** sessions side by side: a second live run in a project gets its own copy and branch (`session_copies.py`), its rows stay under the project (`project_key.py`), the screen keeps run, status, questions and stream per session (`sessionRuns.ts`, `useSessionRuns.js`), and two `gates.bat` runs wait for each other (`tools/gate_lock.py`). Tests: `tests/test_session_copies.py`, `tests/test_server.py`, `tests/test_gate_lock.py`, `frontend/src/sessionRuns.test.ts`.

**Built (2027-01-02, branch `claude/project-thread-nmlcvs`), not closed yet:**

- **f #507** the short route: `finish_small_change` measures the change from git (`short_route.measure`: at most 3 source files and 100 source lines, no risky path), runs the quick check or the related tests, and records the content that passed; `git_push` takes that record in place of a recorded review. Closing a ticket still needs the evaluator's PASS or the user. A JS/TS test now runs in the folder of its `package.json`, also from `gates.bat`. Tests: `tests/test_short_route.py`, `tests/test_gate_changed.py`.

**Fix round 2 (2026-01-02, same branch):**

- **#506** clean-up compares a copy with the commit it was created from (`metadata['copied_from']`), not with `main`, so a copy cut from a `codingdude/...` branch is removed when it has no work of its own; `out_of_project_copy` tokenises quote-aware (a quoted path with spaces is one path, backslashes kept). Tests: `tests/test_sandbox.py`, `tests/test_shell_waste.py`.
- **#514** the workers run of `gate_changed` arms the same watchdog as the full suite, and the test reads `gate_pytest.workers()` instead of pinning `4`. Tests: `tests/test_gate_changed.py`.
- **#519** each delegation gets its own `RunUsage` and its own request budget of `max_requests`, also beside a sibling job; what it may still reach of each session ceiling is the remainder (`fanout_share(..., 1)`), and its spend is added to the run's accumulator, so the session's cost/token ceilings still bind. Tests: `tests/test_delegation_budget.py`.
- **#520** a child's Windows text-mode shell write converted a LF file to CRLF and the diff came back whole-file; `_restore_base_endings` restores the base endings before the diff and the coding brief forbids shell writes. Tests: `tests/test_delegation_endings.py`.
- **Project rule (user):** if the user's text already approves a push or merge, do not ask again (project note 34).

**Built (2026-01-01, branch `codingdude/r116-503-499`):**

- **a #503** — `tools/gate_pytest.py` runs a whole-suite run on 4 pytest-xdist workers (`PYTEST_WORKERS` overrides it, `0` = serial) and arms a `Watchdog` plugin: 30 s after the session finished (`GATE_LINGER_SECONDS`) it prints every live thread's stack to stderr, ends the leftover workers and exits with the recorded exit status. Collect-only node ids are identical under `-n 0` and `-n 4` (2532 collected now; 2482 when #503 was measured, same under both, no difference). Tests: `tests/test_gate_pytest.py`.
- **b #499** — `delegate` takes `branch` or `worktree` (both resolved with `worktrees.branch_worktree` / `existing_worktree`, kept, never torn down; unknown names refused before any spend) and every envelope names the copy it worked in (`tree:` line). A reviewer refuses an empty diff in a git workdir (`planning._review_impl`). The evaluator grades the tree the work landed in (`copy=`), records `graded_workdir` / `graded_commit`, names the tree and commit in its prompt, and refuses an empty diff as `wrong tree / not gradeable` (also for an empty assembled diff). Tests: `tests/test_worktrees.py`, `tests/test_delegation_result.py`, `tests/test_delegate_branch.py`, `tests/test_review_brief.py`, `tests/test_evaluator_tree.py`.

**Follow-ups on the same branch (2026-01-01):**

- `content_tree` uses `shutil.copy2` so the index copy keeps its mtime and git's racy-git guard re-hashes a same-size edit (`tests/test_ticket_closing.py::test_content_tree_sees_a_same_second_same_size_edit`).
- `evaluate_work(branch=, worktree=)` grades that copy; `close_objection` compares the tree of the copy that was graded (`graded_workdir`) instead of the session workdir (`tests/test_evaluator_tree.py`, `tests/test_graded_copy_closing.py`).
- a `write=true` delegate refuses a branch or worktree that resolves to the session's own workdir, before any spend (`tests/test_delegate_branch.py`).
- the memory-compactor loop test waits for the stubbed payload instead of the first archive row (the second CI flake, cause in code-design.md).

- 2026-01-01 follow-up (branch `codingdude/r118-followups`): a serial run on the same tree reports the same counts as the 4-worker run (2,510 passed, 1 skipped; 1,197 s vs 519 s), and the two gate tests that pinned the default worker count now ignore the ambient `PYTEST_WORKERS`; `_resolve_copy` prefers a branch over a same-named worktree directory, and the copy/delegate-branch/consolidation-diff tests the evaluator asked for are added.

**Tickets, in the order the user gave them (2026-12-31).** Logged, not built; each ticket carries its own "Done when" test. Checked first against the board and the open GitHub issues: no board ticket existed for any of them, so new ones were made and each names the GitHub issue it relates to.

| | item | ticket |
|---|---|---|
| a | full suite in parallel: 4 workers by default, same tests and same results | #503 |
| b | delegate works on a named branch or worktree, and a reviewer always gets the diff | #499 (extended) |
| c | a second session while another works; own code copy; local model jobs queue | #504 |
| d | a message to a working session, read at the next step without Stop | #505 |
| e | copies refused outside the project folder; own copies removed when the task ends | #506 |
| f | the short route: a small change gets build, related tests and finish | #507 |
| g | a full green run remembered for that exact code, not repeated before a push | #508 |
| - | the stronger model after two failed tries, not only after an error | #497 (R116) |
| h | a small package per agent: the ticket, files to change, callers and tests | #509 |
| j | time, tokens and change size per ticket; warn when similar work gets slower | #510 |
| i | plan for splitting the biggest code files and archiving old document history | #511 |

Also open: #495 (R111), #498 (R116), #500 (R116), #501 (R117).

**Scope:** tickets only. Nothing is built yet.


