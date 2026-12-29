# HANDOFF.md

Continuity notes between CodingDude development sessions. Replace with the
current state at each handoff; keep it concise and free of personal data
(no user paths, keys, or private hostnames).

## Current state

**Handover for branch `codingdude/subagent-recovery`, 2026-12-29.** The 31
commits from `81aa8e6` (`main` and `origin/main`) to `37de080` were written by
another agent, not by CodingDude. The user wants you to verify the work, close
the tickets and take it through the push gate. Check it; do not take this
document's word. It says where to look and what is weak. Measurements and known
limits are in ROADMAP R111, designs in `code-design.md` (search `R111 #48`).

- **Nothing is pushed, merged or closed.** No independent review has been done.
- 88 files changed, +8,824 / -1,309. Review it per section below, not in one read.
- The server you run in may still be `main`. Then your own tools have the old
  behaviour, and `delegate_many` does not exist. Check `git_sha` in `/health`.
- Three numbers here are **GitHub issues**: 256, 307 and 338. The board tickets
  with those numbers are other, finished work. Do not touch them.

### Tickets on the board (all still `todo`)

Run each check as `uv run pytest -q <files>`.

| Ticket (GitHub) | What changed | Commits | Check | Weak or open |
| --- | --- | --- | --- | --- |
| #483 (355) accept on re-run evidence | `acceptance.py`; `apply.py` rolls back on a red gate or a false claim | `9398dd7`, `6553fbd` | `tests/test_acceptance.py tests/test_apply.py` | Claims that are not safe to re-run are only listed. The gate has no baseline: a tree that was already red blames the first change. |
| #484 (356) one plan, several subagents, one change | `consolidation.py`, `delegate_many` in `tools.py` | `57b6051`, `e6864ff`, `e02e4f2` | `tests/test_consolidation.py` | Children start from `HEAD` and miss uncommitted work. Plans do not survive a restart. |
| #485 (357) independent grade | `evaluate_consolidation` in `evaluator.py` | `526f80e` | `tests/test_consolidation.py tests/test_evaluator_pass.py` | Depends on the model: Gemma's reviewer missed a broken import. In the Bonsai run the repair after NEEDS_WORK was not graded again. |
| #486 (358) outcomes, refusals, cap | `outcomes.py`, table `delegation_outcomes`, `[delegation] max_parallel` | `963d572`, `53125ce` | `tests/test_delegation_outcomes.py` | The table is new; check that `usage` and its queries are untouched, as the ticket asks. |
| #487 (359) the probe | `tools/fanout_probe.py`, numbers in ROADMAP R111 and PRD #4 | `7cf248b`, `a6efe56` | Read "The fan-out probe" | **Decide this one yourself.** The window survived (+1,475 tokens against +10,252), but the full comparison is one finished run, with 3 of 4 units landed. The later runs record time and result, not every metric. |
| #494 (380) kill on Windows | `_end_tree` in `tools.py`; the test helper took an exited process for a live one | `a39c7ae` | `tests/test_run_captured.py`, several times and under load | It was timing dependent, so one green run proves little. |

### GitHub issues (open; partly met)

- **256, visual review:** R97 had already done the review. `4d2f63b` only adds a
  second look at `sample-approval.png`. Two findings stand (faint border, "Revert"
  too strong). The graphic was not changed. Not ready to close on this alone.
- **307, build stamp:** `main` already limited the dirty flag to UI files. `c575eab`
  makes `/health` call the bundle stale only when UI files differ. Nothing
  rebuilds the bundle by itself. Check: `tests/test_ui_stamp.py`.
- **338, memory archive:** `a835b96` adds the `lossy` flag and `compaction_ratio`
  (rule 4 only). Check rules 1 to 3 and both tiers against R107 before closing.
  Check: `tests/test_memory_archive.py`.

### Changes without a ticket

Consider tickets for these, so that each has a spec to be reviewed against.

| Change and why | Commits | Check |
| --- | --- | --- |
| **Runaway thinking.** "Model token limit exceeded" was a thinking loop, not a full window. Retried once with thinking off. | `ae31ca1` | `tests/test_runaway_thinking.py tests/test_context_retry.py` |
| **Model settings from the platform.** `off` never reached the model; window, answer cap and thinking levels now come from `/models`. | `7a09bab`, `c54bab7` | `tests/test_model_capabilities.py tests/test_thinking_roles.py tests/test_context_limits.py` |
| **Stuck subagent.** One runaway held its place for 900 s. Now 300 s, then one more try. A child's whole run still has no deadline. | `d44b7ca` | `tests/test_child_recovery.py` |
| **Repeated text.** A model wrote one fragment for 372 s. Cut off and asked once more. | `4d4ad35` | `tests/test_repetition.py` |
| **Multi-line commands on Windows.** `cmd.exe` ran the first line only and reported success, so a red gate could look green. | `6553fbd` | `tests/test_delegation_exec.py` |
| **Pauses.** Children run the project's gate, not the whole suite, with packages installed first, from a store in the git directory when uv's own is on another drive. | `e02e4f2`, `5f7484b`, `9c57e78` | `tests/test_delegation_exec.py tests/test_worktrees.py` |
| **Trim before refusing.** A run was refused at 73% because trimming began at 80%. | `5f7484b` | `tests/test_context.py` |
| **Main agent uses the quick check.** An instruction, not a block, and not yet measured with a model. | `3d05539` | `tests/test_onboarding.py tests/test_feedback_round1.py` |
| **"This run changed no files."** Shown from git's account. No model checks the summary in that case. | `c7a8a80` | `tests/test_post_run_claims.py`, `frontend/src/runs.test.ts` |
| **Settings screen** replaces the Config panel: a model and thinking level per function, saved at once with Undo. The user approved the design. | `6bc17e6`, `335948f` | `tests/test_config_api.py tests/test_model_catalog.py`, then look at it in the browser |

`31283bf` and `37de080` only repair a test and a line count.

### Evidence

- **Full Python suite at `3d05539`:** 2,204 passed, 1 skipped, 4 failed. One was a
  stale line count in `RESCUE.md`, fixed in `37de080`. Two in `test_mcp.py` and
  one in `test_tools.py` (semgrep over 60 s) failed while the PC was busy and
  passed alone. The suite has **not** been fully green in one run.
- **Frontend at `37de080`:** 365 tests pass, eslint clean. `npm run build` was not
  repeated on that commit. `mypy` was run on changed files, not repeated on all.
- **Live, ticket #374 with subagents, one run each:** Qwen4 35B-A3B left working
  code in 432 s, on code just before `5f7484b`. Bonsai 2.5 27B had it after
  758 s, then hit the 1,500 s limit. **Gemma 4 12B (595 s) and Nemotron (164 s)
  left code that does not load.** Three more Gemma runs, on `6553fbd`,
  landed nothing.
- **Why they broke:** #374's own edits remove a name that `delegation.py` imports,
  and the targeted gate does not load that module. No check without a model
  catches this yet. It is the best next improvement.
- A longer test of `37de080` in a container was being prepared at handover. Ask
  the user for its result.

### Backup

Before PRD #4 was updated with the probe numbers, the database was copied to
`codingdude.db.backup-20261229-083513-before-prd4`, next to the database.
Other backups with that date in the same folder are not from this work.

### Suggested order

1. Wait until no timed test is running. Check out the branch with a clean tree.
2. Check that every module loads (import each one under `codingdude`), then `ruff` and `mypy`, then the test files
   above, one row at a time, against the ticket text and the commits.
3. Look hardest at `tools.py`, `engine.py`, `context.py` and `capabilities.py`:
   the most behaviour changed there.
4. Create tickets for the work without one, if you want them.
5. Run `gates.bat`, the frontend tests, lint and build on a quiet PC. Rerun a
   failure alone before you judge it, and fix what is real.
6. Review the whole diff on both axes and `record_review`. Any later edit voids
   that record, so fix first. Ask the user before merging or pushing.
7. Close a ticket only when its own check and the push gate have passed. Leave
   open what is partly met, and say why.

## Two-tree layout: the live copy never runs the code under development

R113. The server that runs the agent must not import the tree being edited:
an edit in progress that fails to import (`invalid syntax`, `NameError`)
kills the server and needs an external rescue.

- **development tree** — branches, gates, PRs; the session workdir.
- **live tree** — a clone of `main` with its own `.venv` (`uv sync`) and its
  own `frontend/dist`. Start the server from here: its `start-codingdude.bat`.
  Sessions still point their workdir at the development tree, so the agent
  edits there while the running code comes from the live tree.

Promotion: `git pull --ff-only` in the live tree, rebuild `frontend/dist` when
the UI changed, bounce the server. Verify with `/health` — `git_sha` names the
live tree's commit, and `uv run python -c "import codingdude; print(codingdude.__file__)"`
must print a path inside the live tree.

### Post-Mortem: Artifacts SSE delta crash (TypeError reading 'html')

- **Timeline** - 2026-11-12 ~14:25 UTC: user's UI crashed on Artifacts render
  right after the R87 v3 hard refresh. 14:33 diagnosis: `ArtifactStore.watch()`
  shipped `emitted`/`answered` SSE deltas as raw DB rows (`payload_json`, no
  `payload`); snapshot frames were fine, so only in-place card replacement
  crashed, and only `kind='html'` produced the reported TypeError. 14:34 RED
  tests both seams; fix + guards; 14:52 gates green, commit `6d6e6e0`.
- **Impact** - whole React tree unmounted (white screen) whenever an artifact
  changed while the panel was open; no data loss (DB rows were all intact).
- **Contributing factors** - the SSE delta path had no payload assertions; the
  frontend trusted `payload.*` on every kind branch with no error boundary in
  the dock; the widget-vocabulary pin (Python side) silently broke in the #330
  v3 swap because its gates were frontend-only (vitest), so full-suite runs
  had lapsed; per-boot token blocks quick live-API probes (diagnosis went via
  read-only SQLite instead).
- **5 Whys** - crash reading `.html` -> `payload` undefined -> delta was a raw
  row -> `watch()` used `_get()` (raw) where `list()` maps -> the two item
  shapes were never pinned to a shared contract, and no test rendered a
  payload-less card.
- **Action items** -
  | action | owner | priority | status |
  |---|---|---|---|
  | map deltas via `_get_mapped` (watch) | codingdude | P0 | done `6d6e6e0` |
  | payload-less render guard in Artifacts.jsx | codingdude | P0 | done `6d6e6e0` |
  | re-point widget pin at wireloom-adapter.ts | codingdude | P1 | done `6d6e6e0` |
  | full pytest suite after frontend-shape changes (gate discipline) | codingdude | P1 | process rule, adopted |

