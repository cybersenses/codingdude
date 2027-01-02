# Daily workflows

Up: [User Manual](../USER-MANUAL.md) · Next: [Configuration](configuration.md)

## Feature work, with the receipts

1. Describe the task in a session. For non-trivial work the agent proposes a
   **plan** and tracks it in steps.
2. Approve gated actions as they surface — or pre-authorise a recurring
   command with *Approve pattern*.
3. Watch progress in the **Waterfall** (is it working or stalled?) and
   **Output** (what happened, narrated).
4. When it claims done, check the evidence: gates it ran (pytest, lint,
   build) with output cited. A claim without a run doesn't count — that rule
   binds the agent, and you can hold it to yours.
5. **Review changes →** opens the Diff panel: read the diff and the
   symbol-level summary, then commit (a gated action — the agent asks).
6. Before the agent pushes, it runs the **two-axis review** and records it
   (see [The review before a push](#the-review-before-a-push)). Pushing without
   that record is refused, so the review is part of the workflow rather than a
   step that can be skipped.

Work worth tracking lands in the **Planning** panel as tickets under a
roadmap item; the agent keeps statuses current and you can too. A shipped PRD
or tech design moves to `delivered` — not `sunset` or `superseded`, which mean
retired and replaced. The full set of ladders is in
[Panels › Planning](panels.md#planning).

## Reviewing and undoing

- **Diff panel** — the whole working tree vs HEAD, plus per-file
  baseline-vs-current views.
- **Trace panel checkpoints** — every edit is snapshotted; **rewind**
  restores the files. Use this when an experiment went wrong.
- **Suggest mode** (composer checkbox) — agent edits become proposals you
  revert from the diff view instead of direct writes. Useful on code you
  don't want touched without review.
- **Checklists** (composer picker) — run a distilled review checklist
  against the project as a dedicated run.

### Small changes: the short route

A small change gets build, related tests and finish. There is no design round
and no review round, so it costs less time and fewer tokens. CodingDude decides
from git what is small, not the model:

- at most 3 source files and 100 changed source lines since `main` (tests and
  documents do not count);
- nothing about security, data, dependencies, the build or the checks
  themselves;
- no source file deleted, and not more test lines removed than added;
- every changed source file has a related test.

The agent calls `finish_small_change`. It measures the change, runs the
project's quick check (`[fleet].gate` or `gates.bat`) or else the related tests,
and remembers the content that passed. A push of that content needs no recorded
review. It still asks you first, and the full suite runs on the pull request.
Work that grows past the limits is back on the normal route, and a ticket still
needs the evaluator's PASS, or you, to close. Ask for a review whenever you want
one.

### The review before a push

Publishing is gated on a **recorded review of the exact diff being pushed**
(R92). The order is fixed:

1. Run the two-axis review over the branch: **Standards** (does the code follow
   this repository's documented standards?) and **Spec** (does it do what the
   ticket or spec asked for?). Both axes are required — a blank one is
   rejected, because a single-axis review is how a finding gets missed.
2. Verify each finding against the code before acting on it, then fix the real
   ones. Fixing changes the diff.
3. Call `record_review(standards=..., spec=...)` describing what each axis
   found — a finding that was fixed, or an explicit "no findings".
4. Push.

The record is keyed to the content of the diff, so amending a message or
rebasing without changing content keeps it valid, and changing a single byte of
the diff voids it — which is exactly what forces step 2 to happen before step 3
and not after. A `git push` spelled out in a shell command is refused outright,
so the obvious second route is closed. The ceiling is honest: that refusal is a
pattern match, so a *script* invoked by name that pushes internally is not
caught — closing that needs the sandbox layer, not a regex.

There is an honest ceiling to state plainly: the gate proves a review was
recorded, not that it was competent — an agent can record one it did not
perform. What it guarantees is that publishing requires a deliberate,
axis-labelled act instead of merely being remembered. That is why the post-push
review still exists as a failsafe.

## Keeping cost and context sane

- **Cost panel** — per-model and per-request usage. Add a `[models.pricing]`
  table (see [Configuration](configuration.md#pricing)) and costs show in
  USD.
- **Model selector** (composer) — run throwaway steps on the cheap
  `subagent` model slot instead of `main`.
- **`thinking`** (config) — on models that support it (GLM profiles), a
  lower thinking level is a real cost lever; `off` disables it.
- **`prompt_cache`** (config, default `"1h"`) — caches the long prefix that
  every turn re-reads, so context is billed as cache reads instead of fresh
  input where the provider supports it. Models with implicit caching (DeepSeek,
  GLM) ignore the setting, which is a correct no-op rather than a
  misconfiguration. Set `false` to disable, or name a retention tier; see
  [Configuration › prompt caching](configuration.md#prompt-caching).
- **`request_limit`** (config, default 500) — caps model requests per run so
  a long session isn't cut off by the library default.
- **Context meter** (sidebar) — above 80 % the next compaction is near;
  compaction summarises history so long sessions keep working.
- **Two compaction paths** — at run start, old turns are summarised (that
  summary is also banked as memory); *during* a run, a mechanical per-request
  guard compacts whenever the estimate crosses the threshold, without calling
  the model. The guard is what stops a long session from growing until the
  provider rejects it with a context-length error; when it fires, the trace
  carries a `CONTEXT_COMPACTED` event. Turn it off with
  `compact_per_request = false` under `[models]` only if you want the old
  behaviour.
- **Budget caps** — headless runs: `--budget USD` (hard stop). Delegated
  sub-agents: `[delegation]` ceilings in config. See
  [Configuration](configuration.md#shell-delegation-planning).

## Understanding code before changing it

- **Graph panel with a file open** — call graph, test evidence (which tests
  reference the file, mutation kill rate), and for Python a control-flow
  graph that flags dead code.
- **Graph panel without a file** — module map, project structure, and
  the **repo Q&A** box: ask "where is authentication enforced?" and get an
  answer with citations.
- **Ask in chat** — "show me where sessions are authorised" opens the file
  in the editor with the lines highlighted, both for fresh answers and via
  clickable citations in old messages.

## Delegating

The agent can delegate read-only or background work to parallel sub-agents
(reviews, research) using the `subagent` model slot. Per-delegation ceilings
(`[delegation] max_requests`, `max_cost_usd`) abort a runaway sub-agent with
a readable result instead of burning the session budget.

For a change that splits into independent parts, the agent can hand each part to
its own sub-agent:

1. `plan_fanout` finds parts that share no code and prices them. If the parts
   are coupled, or splitting costs more, it says to do the work in one piece.
2. `delegate_many` runs the sub-agents, each in its own copy of the project,
   `[delegation] max_parallel` at a time.
3. Their changes are applied one at a time. After each one the project's
   [gate](configuration.md#the-fleet-gate) runs, along with the checks the
   sub-agent claimed to have passed. A change that fails is taken back out.
4. A separate read-only reviewer compares the result with what was claimed.

You get one summary: what landed, the evidence, what did not land and why, and
the cost. The change is left in your working tree, uncommitted.

## Memory that survives the session

Facts you state ("in this repo, always run gates via uv") and solutions the
agent proved are banked in **Memory** and recalled by relevance later.
Standing per-project rules belong in **project notes** (Notes panel) or
`AGENT.md` — see [Extending › directives](extending.md#directives).

## Headless and CI

```bash
uv run codingdude run "fix the failing test in tests/test_auth.py" \
    --workdir . --budget 2.00 --fix-loop
```

- `--yolo` auto-approves gated actions (scripting only — headless otherwise
  fails safe with exit 2 when an approval is needed).
- `--fix-loop` runs tests after the task and feeds failures back (max
  3 rounds).
- Exit codes: `0` finished, `1` failed, `2` needs approval (gate-aborted),
  `3` budget exceeded. See
  [Reference › CLI](reference.md#cli-commands).
- **Evals** — record a real session as a scenario
  (`codingdude eval --record SESSION_ID --name my-flow --out scenarios/flow.json
  --check gates-passed`) and replay it later (`codingdude eval --scenarios
  scenarios/`) as a regression check.

## When a run misbehaves

- Stalled? The AgentStrip's `quiet Ns` turns red after ~2 minutes — check
  **Waterfall** for the hung span, then **Stop**.
- **Output** shows the event log per run; **Trace** the raw events.
- Worker and server logs live in `~/.codingdude/logs/` — see
  [Reference › troubleshooting](reference.md#troubleshooting).
