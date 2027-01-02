# HANDOFF.md

Continuity notes between CodingDude development sessions. Replace with the
current state at each handoff; keep it concise and free of personal data
(no user paths, keys, or private hostnames).

## Current state

**Start here, 2027-01-02 (#506, #504).** Built by Claude in the cloud, at the
user's request, on branch `claude/project-thread-aml3oe`:

- **#506** `remove_worktree` prunes after its own file removal too, so git's
  worktree list and the branch are clean whichever way the files went
  (`tests/test_worktrees.py`).
- **#504, files** the first live run in a project has the project folder. A run
  of another session that starts beside it gets its own copy,
  `.codingdude-worktrees/session-<id>` on branch `codingdude/session-<id>`, from
  the last commit (`session_copies.py`). Tickets, notes and memory stay with the
  project (`project_key.py`). The server removes a copy only when it holds no
  unsaved and no unmerged work. Without a git commit to copy, the second run is
  refused (`tests/test_session_copies.py`, `tests/test_server.py`).
- **#504, screen** every session has its own run state and event stream
  (`frontend/src/sessionRuns.ts`, `frontend/src/store/useSessionRuns.js`). The
  session list shows `working` or `needs you`, and the chat names the copy.
- **#504, gates** two `gates.bat` runs on one PC wait for each other
  (`tools/gate_lock.py`); the lock ends with its process.

Both tickets are still open: the user closes them after the evaluator's PASS.

**#505, a message to a working session.** Built, open until the user closes it.

- The chat always sends `message_id` with `POST /sessions/{id}/runs`. A working
  session then gets the text as a message (`queued`); without an id a new run
  still replaces the running one.
- `src/codingdude/inbox.py` offers it to the running agent, which reads it with
  its next model request. It counts as stored only when that exchange is
  persisted, so a failed request does not lose it.
- What a finished or failed run never read starts the next run
  (`RunChannel.on_unread`). After Stop it goes back into the message box.
- It never answers a question or an approval. An image message waits for a run
  of its own. During the fix-until-green loop a message waits for the next run.
- Tests: `tests/test_inbox.py`, the #505 part of `tests/test_server.py`,
  `frontend/src/sessionRuns.test.ts`.

**#507, the short route for small changes.** Built, open until the user closes
it.

- `src/codingdude/short_route.py` decides from git what is small: at most 3
  source files and 100 source lines since the published main branch, no risky
  path, no deleted source file, every changed source file covered by a test.
- The agent calls `finish_small_change`: measure, quick check or related tests,
  record the content that passed. `git_push` takes that record in place of
  `record_review` and measures again. Everything else takes the normal route.
- It does not close tickets. The agent is told the limits in its instructions
  (`guidance.short_route_block`).
- A JS/TS test runs in the folder of its `package.json`; `gates.bat` used to
  hand it to pytest, which refused it.
- Tests: `tests/test_short_route.py`, `tests/test_gate_changed.py`.

**Start here, 2026-01-01 (batch 2).** Branch `codingdude/r118-506-edit-read-gate`
(one branch, one PR) carries R118 items **#506**, **#512**, **#513** and
**#514**:

- **#512** `edit_file` never changes line endings outside the edited lines,
  mixed CRLF/LF files included; new lines use the ending of the lines around
  them (`editmatch._restore_endings`, `adapt_newlines`, `anchor_ending`;
  `tests/test_editmatch.py`).
- **#513** `read_file` takes optional `start_line` / `end_line`; a range read
  reports the total number of lines and what was left out, and the byte cap
  now says how many lines it omitted (`tests/test_tools.py`).
- **#514** `gates.bat` with no arguments runs ruff, mypy and the covering
  tests of the changed files via the #496 check (`tools/gate_changed.py`);
  `gates.bat --full` runs the whole suite and keeps the workers and watchdog
  even with options such as `-k` or `--lf` (`tools/gate_pytest.py
  --full`; `tests/test_gate_changed.py`, `tests/test_gate_pytest.py`,
  `tests/test_gates_parity.py`).
- **#506** a worktree or branch copy outside the project folder is refused
  naming the folder; a sandbox copy the agent created is removed on the run's
  exit path (abort and error included); a crash leftover is listed on the next
  start and removed with `worktree_remove(name)` in one call
  (`tests/test_worktrees.py`, `tests/test_delegate_branch.py`,
  `tests/test_sandbox.py`).

**Project rule (user, 2026-01-01): never run the full test suite on this PC.**
The full suite runs once on GitHub CI. Locally use `gates.bat` with no
arguments (ruff, mypy, covering tests of changed files). `gates.bat --full`
exists for CI parity and is not run here.

**Earlier on the same day.** Branch `codingdude/r116-503-499` (one branch, one
PR, checked out in the session workdir — the delegate/apply toolchain reads only
the session workdir, so the branch lives there) carries R118 items **a**
and **b**:

- **#503** the whole-suite run uses 4 pytest-xdist workers (`PYTEST_WORKERS`
  overrides, `0` = serial) and a watchdog prints every live thread's stack 30 s
  after the session finished, ends the leftover workers and exits with the real
  exit status (`tools/gate_pytest.py`, `tests/test_gate_pytest.py`). Collected
  node ids are identical with `-n 0` and `-n 4` (2532 collected now; 2482 when
  #503 was measured).
- **#499** `delegate` takes `branch=` / `worktree=` and names the copy in its
  envelope (`tree:`); a reviewer refuses an empty diff in a git workdir; the
  evaluator grades the tree the work landed in (`copy=`), records
  `graded_workdir` / `graded_commit` and refuses an empty diff as
  `wrong tree / not gradeable`.

Follow-ups on the same branch (2026-01-01, all delegated to `coder`):

- `content_tree` copies the index with `shutil.copy2`, not `copyfile`: a copy
  stamped with the current time defeats git's racy-git guard, so a same-size
  edit in the same second went unseen (`tests/test_ticket_closing.py`).
- `evaluate_work` takes `branch=` / `worktree=` and passes it on as `copy`;
  `close_objection` compares the files of the copy that was graded when the
  PASS record carries `graded_workdir` (`tests/test_evaluator_tree.py`,
  `tests/test_graded_copy_closing.py`).
- a `write=true` delegate refuses the session's own workdir, whether named by
  absolute path or by the branch checked out here (`tests/test_delegate_branch.py`).
- `test_memory_compactor.py::test_the_server_loop_compacts_without_anyone_awaiting_it`
  waited on the first archive row but asserted the oldest message, which is
  written last: the poll now waits for the stubbed payload (both assertions
  unchanged). That was the second CI flake.

Then, after the evaluator passes on #503 and #499, branch
`codingdude/r118-followups` (2026-01-01):

- #503: a serial run (`PYTEST_WORKERS=0`) of 2,511 tests on branch codingdude/r118-followups gave the
  same counts as the 4-worker run (2,510 passed, 1 skipped; 1,197 s vs 519 s).
  It also exposed two gate tests that read the ambient `PYTEST_WORKERS` while
  pinning the default; they now pass an explicit empty env.
- #499: `_resolve_copy` prefers the branch over a same-named worktree
  directory; the copy-grading test grades a genuinely separate worktree; the
  delegate-on-branch end-to-end test and the consolidation assembled-diff
  tests are added (`tests/test_delegate_branch_edit.py`,
  `tests/test_evaluator_copy_resolution.py`, `tests/test_consolidation.py`).
Models for this work: main, architect, designer, evaluator = DeepSeek
(`deepseek-flash`); coder, debugger, researcher = `fermion:neutrino-2`. The
development work of this branch was done by delegated coders: `delegate` with
`write=true` and a narrow brief (exact snippets, one file set, a fast
acceptance command). Give the coder one file set and the exact lines; a broad
brief burns its 40-request budget reading.

Earlier on main: **#496 is merged and pushed** (PR #418, `af56248`) — the
covering check runs the test files that import a file the agent just edited,
inside a 30 s budget, once per group of edits. Design in `code-design.md`,
search `R116`.

**Still open in R118:** items c–j (#504–#511) and #495, #497, #498, #500,
#501.

**Still open:** the tickets under "Next work" below, and **#487 (359) the fan-out
probe** — merged, with one finished fan-out behind it: 3 of 4 units right in the
tree, two of three runs unfinished in 15 minutes. The user decides whether that
is enough.

**One flake, recorded:** `tests/test_ticket_closing.py::test_a_pass_is_for_the_files_it_graded_committed_or_not`
failed once on PR #418's first CI run (a `TypeError` on a `None` objection) and
passed on the re-run with no code change. It passed in `gates.bat` on the branch.

### Next work

The user's list of 2026-12-31, in their order. Logged as tickets, not built
(roadmap item R118; each ticket carries its own "Done when" test):

- **a** #503 the full suite in parallel: 4 workers by default, same tests and
  same results.
- **b** #499 the evaluator grades the copy where the work was done — extended: a
  delegate works on a named branch or worktree, and a reviewer always gets the
  diff. Its retry half (5 tool retries for the child) and its partial-return
  half are already built on PR #421.
- **c** #504 a second session while another works: its own code copy, and local
  model jobs queue.
- **d** #505 a message to a working session, read at the next step, without Stop.
- **e** #506 code copies refused outside the project folder; the agent's own
  copies removed when the task ends.
- **f** #507 the short route: a small change gets build, related tests and finish.
- **g** #508 a full green run remembered for that exact code, not repeated before
  a push.
- **#497** the stronger model takes over after two failed tries.
- **h** #509 a small package per agent: the ticket, the files to change, their
  callers and tests.
- **j** #510 time, tokens and change size per ticket, with a warning when similar
  work gets slower.
- **i** #511 plan for splitting the biggest code files and archiving old history
  from the big documents.
- Also open: **#495** a re-run claim uses the workdir's own tools, **#498** close a
  merge out, **#500** look for existing branches and commits of a ticket first,
  **#501** hide API keys in all tool output.

Each new ticket names the GitHub issue it relates to (384 for a and g, 399 with
387 and 389 for f, 389 and 402 for h, 405 for j). The issues are not on the local
board, and the mirror has no way to link an existing issue: it creates a new one
per ticket, so expect a second issue that cites the first.

### Models set for this work

| Work | Model | Thinking |
| --- | --- | --- |
| Main agent, vision | DeepSeek | medium |
| Architect, designer, evaluator and reviews | DeepSeek | high |
| Coder, debugger, researcher, other subagents | Inkling 2 Mini, local | low |

- Give Inkling small, clear pieces: one file, one change, one check. It runs one
  request at a time, so `max_parallel` is 1. Its window is set to 127,040 tokens.
- Its server does not report thinking levels, so CodingDude does not send one
  (issue 390). The server's own default is low, which is what we want.
- Ticket 374 is not a fair coding test: its text itself orders the edit that
  breaks `delegation.py`. Use it only to test whether a reviewer notices.

### The handover as written on 2026-12-29, before the merge

Kept as the record of what that session was asked to check. Its "nothing is
merged or closed" is no longer true: everything it lists was merged as `1ea9004`
or is one of the two tickets still open above.

**Handover for branch `codingdude/subagent-recovery`, 2026-12-29.** The
commits after `81aa8e6` (`main` and `origin/main`) were written by
another agent, not by CodingDude. The user wants you to verify the work, close
the tickets and take it through the push gate. Check it; do not take this
document's word. It says where to look and what is weak.

- **Nothing is pushed, merged or closed.** No independent review has been done.
- About 130 files changed. Review it per section below, not in one read.
- What is left is yours: the independent review, the push gate, closing. The user
  decides on merging and pushing.
- Check `git_sha` in `/health`: it must name this branch's last commit. If it names
  `81aa8e6`, you run `main`: your tools have the old behaviour and there is no
  `delegate_many`.
- Three numbers here are **GitHub issues**: 256, 307 and 338. The board tickets
  with those numbers are other, finished work. Do not touch them.

### The tickets as they stood before the merge (all now done)

Run each check as `uv run pytest -q <files>`.

| Ticket (GitHub) | What changed | Commits | Check | Weak or open |
| --- | --- | --- | --- | --- |
| #483 (355) accept on re-run evidence | `acceptance.py`; `apply.py` rolls back on a red gate or a false claim | `9398dd7`, `6553fbd` | `tests/test_acceptance.py tests/test_apply.py` | Claims that are not safe to re-run are only listed. The gate has no baseline: a tree that was already red blames the first change. |
| #484 (356) one plan, several subagents, one change | `consolidation.py`, `delegate_many` in `tools.py` | `57b6051`, `e6864ff`, `e02e4f2` | `tests/test_consolidation.py` | Plans do not survive a restart. Children now start from the tree as it is, uncommitted work included (`c1a291a`). |
| #485 (357) independent grade | `evaluate_consolidation` in `evaluator.py` | `526f80e` | `tests/test_consolidation.py tests/test_evaluator_pass.py` | Depends on the model: Gemma's reviewer missed a broken import. In the Bonsai run the repair after NEEDS_WORK was not graded again. A grader out of requests lost all it had read until `e193ec1`. |
| #486 (358) outcomes, refusals, cap | `outcomes.py`, table `delegation_outcomes`, `[delegation] max_parallel` | `963d572`, `53125ce` | `tests/test_delegation_outcomes.py` | The table is new; check that `usage` and its queries are untouched, as the ticket asks. |
| #487 (359) the probe | `tools/fanout_probe.py`, numbers in ROADMAP R111 and PRD #4 | `7cf248b`, `a6efe56` | Read "The fan-out probe" | **Decide this one yourself.** The window survived (+1,475 tokens against +10,252), but the full comparison is one finished run, with 3 of 4 units landed. The later runs record time and result, not every metric. |
| #494 (380) kill on Windows | `_end_tree` in `tools.py`; the test helper took an exited process for a live one | `a39c7ae` | `tests/test_run_captured.py`, several times and under load | It was timing dependent, so one green run proves little. |

### GitHub issues (open; partly met)

- **256, visual review:** R97 had already done the review. `4d2f63b` only adds a
  second look at `sample-approval.png`. `18c13e2` fixes both findings of that look
  (faint border, "Revert" too strong) in the screens themselves.
- **257, architecture and screens:** `18c13e2`. Every panel was opened in a separate
  copy: 21 panels, no page errors. Four more defects were found and fixed, see R98
  "Second look". Check: `tools/ui_smoke.py`, and look at the Map and Structure panels.
- **307, build stamp:** `main` already limited the dirty flag to UI files. `c575eab`
  makes `/health` call the bundle stale only when UI files differ. Nothing
  rebuilds the bundle by itself. Check: `tests/test_ui_stamp.py`.
- **338, memory archive:** `a835b96` adds the `lossy` flag and `compaction_ratio`
  (rule 4), `18a7dab` the summaries by a model. They run on a model on the user's own PC only, while
  CodingDude is idle. There is no switch to turn them off. Tried on a copy: 12 of 12
  real memories got a good summary.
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

| **Files that no longer load.** Checked without a model after each run; the agent repairs first. It finds the #374 mistake that two models left behind. | `1ed5c8b` | `tests/test_load_check.py` |
| **A ticket closes on a PASS or on the user's word**, not on NEEDS_WORK or silence. "Close anyway" is the override. | `1b3aaa1` | `tests/test_ticket_closing.py` |
| **Backup model for every function.** Only the fallback the user configured, and the chat says when it takes over. | `aa727d0` | `tests/test_function_backup.py` |
| **What a writing subagent gets.** Edit tools inside its brief, the tree as it is now, its own price on the approval card. | `c1a291a` | `tests/test_delegation_child.py` |
| **Lookups and ruff for subagents.** `find_definition` and `find_references` for all, also the evaluator and reviewer; new ruff findings go back once. | `a69e3ab` | `tests/test_delegation_child.py tests/test_ast.py` |
| **A grader out of requests** is asked for its verdict with what it has read, not with nothing. | `e193ec1` | `tests/test_child_recovery.py` |
| **Failures name their cause**, also behind a backup model. | `42d9339` | `tests/test_function_backup.py` |
| **Limit on thinking per answer.** 8,000 tokens for a model on this computer, then once more without thinking. | `dbb8d4d` | `tests/test_thinking_limit.py` |
| **Code tools.** Audit, call graph, impact, definitions and references per language. Partly written by Qwen4. | `de0a286` | `tests/test_audit_finds_tools.py tests/test_agent_graph_tools.py tests/test_definitions_languages.py tests/test_find_references_languages.py tests/test_honest_languages.py` |
| **`check_code`** runs the project's own linter and type checker. | `c548497` | `tests/test_check_code.py` |
| **Warning about broken syntax** after an edit. | `50dc08d` | `tests/test_syntax_check.py` |

`31283bf` and `37de080` only repair a test and a line count.

### Good to know

- Turning subagents off does not turn the evaluator off. It is a separate function.
- The fan-out verdict still weighs only the main agent's window. The subagents'
  tokens and time are shown beside it and do not decide. That is a choice to discuss.
- A subagent's run ends when the same edit fails twice in a row (one retry). Qwen4
  lost a run to this. It is not changed; discuss it with the user.
- CodeGraph is not given to subagents: from a worktree it answers for the main tree.

### Earlier tickets graded again

Qwen4 graded the work behind issues 297 and 346 again, against today's files.
376, 378 and 379: PASS. 375, 377, 381 and 475: NEEDS_WORK. Another agent checked
every complaint in those four and found no defect:

- 375 counted two of our own files as foreign, and later tickets' functions as extra.
- 377 quoted a typing error that is not in `Map.jsx`. A second run passed it.
- 381 objects to serving the build page when no export exists. That is the fallback.
- 475 could not find tech design #11. It is in the database and was rewritten.

The evaluator cannot read the database or run tests. Expect such false alarms.

**Thinking level, Qwen4, small sample:** two small coding tasks failed with
thinking off and were right on low (84 and 111 s) and high (139 and 379 s). As a
judge, low and high both caught a planted fault twice in two.

### Evidence

- **Full Python suite at `a386a95`, on the upgraded packages:** 2,398 passed, none
  failed. `ruff` and `mypy` clean. `test_mcp.py::test_preflight_verifies_servers_concurrently`
  works against the clock and can fail on a busy PC; rerun it alone.
- **Frontend at `a386a95`:** 370 tests pass, lint clean, build ok.
- **Live, ticket #374 with subagents, one run each:** Qwen4 35B-A3B left working
  code in 432 s, on code just before `5f7484b`. Bonsai 2.5 27B had it after
  758 s, then hit the 1,500 s limit. **Gemma 4 12B (595 s) and Nemotron (164 s)
  left code that does not load.** Three more Gemma runs, on `6553fbd`,
  landed nothing.
- **Why they broke:** #374's own edits remove a name that `delegation.py` imports,
  and the targeted gate does not load that module. `load_check.py` (`1ed5c8b`)
  now finds it.
- **Known vulnerabilities:** `dependency_audit` found 37 in Python packages and 6 in
  npm packages. `a386a95` upgrades them, in the lock files only. **New on 2026-12-31:** 
  `npm audit` reports one high-severity advisory in `js-yaml` (GHSA-2xrw-5p2q-h55j). Fix it in this review.
  After merging run `uv sync --inexact`, and `npm ci` plus a build in `frontend`.
- A longer test of `37de080` in a container was run by another agent. Ask the user
  for its result.

### Backup

Before PRD #4 was updated with the probe numbers, the database was copied to
`codingdude.db.backup-20261229-083513-before-prd4`, next to the database.
Before questions 4 and 6 were answered in it, a second copy was made:
`codingdude.db.backup-20261229-163924-before-prd4-q4-q6`.
Other backups with that date in the same folder are not from this work.

### Suggested order (carried out; the review is in `1ea9004`)

1. Done: the branch is checked out, with its packages and frontend build.
2. Check that every module loads (`load_check.py`, or import each one), then `ruff` and `mypy`, then the test files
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

