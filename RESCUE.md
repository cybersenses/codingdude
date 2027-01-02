# RESCUE.md — recovery sheet for the R59 P0/P1 frontend refactor

**Read this first if a session died, the UI is broken, or you are an AI taking over with no context.**
Owner: CodingDude. Last updated: R118 — §1 `App.jsx` count moved 462 → 467 for messages to a working session (#505, sixteenth refresh). Earlier: R118 — §1 `App.jsx` count moved 781 → 462 when the run state moved to `store/useSessionRuns.js` (#504, fifteenth refresh). Earlier: R111 — §1 `App.jsx` count moved 772 → 781 for saying when a backup model took over (fourteenth refresh). Earlier: R111 — §1 `App.jsx` count moved 768 → 772 for saying what a run left unable to load (thirteenth refresh). Earlier: R111 — §1 `App.jsx` count moved 763 → 768 for saying when a run changed no files (twelfth refresh). Earlier: Settings screen — §1 `App.jsx` count moved 758 → 763 for the chat model menu following Settings (eleventh refresh). Earlier: R100 review — §1 `App.jsx` count moved 759 → 758 when the review deleted the trace-switch seeding effect (tenth refresh). Earlier: R100 — §1 `App.jsx` count moved 723 → 759 for the per-run trace switch (ninth refresh). Earlier: R87 v2 wave — §1 `App.jsx` count (719→723, `3df4f9d` #323–#327 net +4).

---

## 0b. Handback note: worker crash "invalid syntax (db.py, line 263)" (2026-12-22)

**Symptom.** Every run failed with `worker exited unexpectedly (code 1)` and stderr
`worker error: invalid syntax (db.py, line 263)` (run `bIvHVVgzn7U`).

**Cause.** A self-edit (an unfinished change that adds a `keywords` column to the memory
archive) went wrong in `src/codingdude/db.py`. Instead of a small schema change, the edit
pasted a second copy of the whole file header and schema, with `...` placeholders, into
the middle of the `_SCHEMA` string. It ended with the model's raw tool-call tokens
(`<tool_call|><|channel>thought ...`), which shows the local model's output leaked into the
edit. Line 263 is where the pasted docstring closed the schema string. The matching edits
in `memory_archive.py` and `memory_compactor.py` were syntactically fine but query a
`keywords` column the schema doesn't have, so 27 memory tests failed with
`table memory_archive has no column named keywords`.

**Fix applied.** All three files restored to HEAD (the #474 commit, squash-merged as `9a2b195`). Nothing was lost: copies of
the three edited files and the whole diff (`uncommitted-all.patch`) are in
`.scratch/rescue-20261222/`. Verified: the worker, engine, db and memory modules import, and
the db and memory tests pass. No server restart is needed.

**Resumed, differently (ticket #476).** The subject-indexing work landed as an FTS5 index
(`memory_archive_fts`) over `subject` and `digest`, not as a stored `keywords` column: the
rescued copies in `.scratch/rescue-20261222/` were a first pass that dropped the ranked
search, so they were not reused. Nothing to resume; the rescued files stay as a record.
Run `.venv\Scripts\python.exe -c "import codingdude.worker"` and the memory tests before
any run.

**Second time in two days (see 0a).** A local model editing CodingDude's own source can
leave it unable to start, because workers import the working tree live. Before a
self-edit run, commit or stash. After a crash at startup, run `git status` and `git diff`
first.
## 0a. Handback note: worker crash "name 'ContextManager' is not defined" (2026-12-21)

**Symptom.** Every run failed at once with `worker exited unexpectedly (code 1)` and
stderr `worker error: name 'ContextManager' is not defined` (seen on run `Sr7la8X_b2Y`).

**Cause.** An unfinished, uncommitted edit to `src/codingdude/run_pipeline.py` (the R109
memory-archive work, see `ROADMAP.md` R109 and its untracked store module, since
parked as `.scratch/archive_r109_prototype.py`)
had (a) replaced the import `from .context import DEFAULT_PART_CHARS, ContextManager,
mechanical_compact` with `from .archive import MemoryArchiveStore, ArchiveEntry`, while
type hints such as `-> ContextManager` still needed it, and (b) un-indented the body of
`class HistoryManager` into bare module-level functions, deleting the class. The worker
imports the repo source live (editable install), so a broken file in the working tree
breaks every run, even though the already-running server looked healthy.

**Fix applied.** `run_pipeline.py` restored to HEAD (`git checkout -- src/codingdude/run_pipeline.py`).
Nothing was lost: the broken edit is kept as `.scratch/run_pipeline-broken-20261221.patch`
(diff) and `.scratch/run_pipeline-broken-20261221.py` (full file). The half-built store
module was parked as `.scratch/archive_r109_prototype.py`; the ROADMAP R109 section stays.
Verified: `import codingdude.run_pipeline,
codingdude.worker, codingdude.engine` ok, a headless `codingdude.cli run` got through the
worker and made tool calls, and 144 tests touching run_pipeline pass. No server restart needed.

**If it happens again.** Run `git status` and `git diff` in the repo first: a worker crash
with a `NameError`/`ImportError` right at start almost always means an uncommitted
self-edit broke the source. Probe: `.venv\Scripts\python.exe -c "import codingdude.worker"`.
To recover: save the diff (`git diff > .scratch\x.patch`), then `git checkout -- <file>`.
To resume the R109 work: `git apply .scratch/run_pipeline-broken-20261221.patch`, then put
`ContextManager` (and `DEFAULT_PART_CHARS`, `mechanical_compact`) back in the imports and
re-indent the `HistoryManager` methods under the class before running anything.
## 0. Handback note — R66 security overhaul (2026-10-26)

Read this before the R59 sections below; the backend moved on while the UI did not.

**What happened.** A full security scan (bandit, semgrep, npm audit, pip-audit, manual
auth/path/XSS review) was remediated under roadmap item **R66**, issues #248–#252, with
follow-up #253 still open (pydantic-ai ≥2.54 adaptation). Per-finding status lives in
`ROADMAP.md` under `## R66`; the commits are `aec851a` (dompurify pin), `5c149c6` (dep
floors raised, pydantic-ai pinned `>=2.53,<2.54`), `28e084d` (gh tools argv-only, no
shell), `356b87b` (mermaid `securityLevel: 'strict'`), `8f9cac2` + `c3b3397`
(constant-time token compares in the server auth seams). The `#250` auth-seam
tests moved from `test_server.py` to `tests/test_server_auth.py` (four broader
auth tests remain in `test_server.py`).

**The breakage this caused (and its fix).** The dep bump could not be applied to the
live `.venv` because the running server held `.pyd` file locks, so 733aa10 validated
against a side venv and left the note *"needs one user bounce + uv sync to finish that
env"*. The bounce + sync did not happen until 2026-10-26, and until then `python -m
codingdude.cli serve` died with `ModuleNotFoundError: No module named 'codingdude'`
(probe: `.venv/Scripts/python.exe -c "import codingdude"` failed before `uv sync`,
succeeds after). **Fix: stop any running server, run `uv sync`, start again.** Verified
2026-10-26: server on port 8765 answered `/health` with `{"ok":true,"version":"0.4.0",
"git_sha":"161ee61"}` [probe: Invoke-RestMethod http://127.0.0.1:8765/health, re-probed
at handback — point-in-time reading: `_git_sha()` reports live HEAD, so the sha advances
with every commit; the number above is the sha the rescue validated]. If the server will
not start after a dependency change, check this first — the code is usually fine; the
venv is stale.

**Follow-up failure (2026-10-27), same root cause.** After the sync, the server died at
startup with `ImportError: cannot import name '__version__' from 'websockets' (unknown
location)` raised from `uvicorn/protocols/websockets/websockets_sansio_impl.py` (probe:
traceback captured from `python -m codingdude.cli serve`). Cause: the sync that ran while
the old server still held `.pyd` locks had **half-removed** packages — `websockets`,
`charset_normalizer` and `primp` each had two dist-infos (old + new) and `websockets`
had lost its `__init__.py` (probe: `ls .venv/Lib/site-packages | grep dist-info |
sed 's/-[0-9].*//' | sort | uniq -d` printed all three). Fix that worked:
`uv sync --reinstall-package websockets --reinstall-package charset-normalizer
--reinstall-package primp`, then delete the stale old-version dist-info dirs by hand
(uv will not clean metadata it did not install itself). Verified 2026-10-27: `/health`
ok and `/runs/{id}/ws` handshake correctly rejected with HTTP 403 (auth seam working,
not a crash). **Rule: never `uv sync` while a server is running from that venv — stop
it first, or expect half-removed packages.**

**Separate incident (2026-10-27), not local.** Chats failed with Z.ai `code 1211 Unknown
Model` for `glm-5.3-flash[1m]` — the `[1m]` long-context suffix disappeared from Z.ai's
model catalog entirely (probes: raw POST to the coding endpoint, `GET /models` on both
endpoints — only bare names like `glm-5.3-flash` are served now). Local code was
innocent: `_model_from_name` passes the name verbatim and always targets
`fallback_base_url` (the coding endpoint). Fix: dropped `[1m]` from `main`/`fallback`/
`subagent` in `~/.codingdude/config.toml` (backup at `config.toml.bak-20261027`);
verified end-to-end via Engine model resolution + one real completion.



## 1. Snapshot (update this table every time the state moves)

| Item | Value |
|---|---|
| Repo | `G:\pydantic` (branch `main`) |
| Last known-good commit | `c3b3397` — R66 security overhaul complete (#248–#252: dep floors raised with pydantic-ai `<2.54`, gh argv-only, constant-time auth); venv re-synced after the breakage below, server healthy on `/health` (gates: pytest 878/1 skipped, ruff, mypy clean). Last UI known-good is unchanged: `300f25a` — R65 sash affordance (gates: vitest 175, pytest 875/1, smoke 20/20 exit 0) |
| Restore tag | `pre-r59-p0` → `c1e216c` (created before any refactor; **do not delete**) |
| Working tree at kickoff | clean except `M ROADMAP.md` (R59 item) |
| Risk area | `frontend/src/` — React UI |
| Backend | untouched by R59 (Python, `src/codingdude/`) |
| `App.jsx` size | history row, all counts are as-of-then (historical): 3288 at kickoff → **1337** after P0 → **1439** after #233 → **1488** after P1 → **1501** after the lazy-import split → **1500** after review deleted a duplicated comment block → **1498** after #232 removed the inert `refreshKey` chain → **1500** (historical) after R59 P2 passed `workdir` to the dock shell and moved `MEMORY_LIMIT` to `limits.ts` (post-push review then removed the dead `processes` prop). Today's figure is the last one. P1 is additive: `workspace/` is 485 lines across three files — `Workspace.jsx` 274, `catalogue.ts` 96, `catalogue.test.ts` 115 — and `App.jsx` only gained the flag, the shared prop bags and `React.lazy`/`Suspense` (historical: all counts as-of-then). P4 then deleted the classic shell — `App.jsx` is now 467 lines (a post-push review once took it to 674; R69 #261's reveal-code dispatch added seven and its post-push review two more; R80-3 #295's WORKER_HALTED terminal handling added five; the DE-6 ask-card sequence ids and long-run composer state added twenty-one more; the post-push review's shared ask-card builder one more; R81 #307's model-picker combobox wiring added nine more; the R87 v2 wave's `3df4f9d` added five and removed one; R100's per-run trace switch state and its status poll added thirty-six; the R100 review then deleted the seeding effect that stamped the config default into `localStorage`, minus one; the chat model menu following Settings added five; saying when a run changed no files added five; saying what a run left unable to load added four; saying when a backup took over added nine; #504 moved the run state to `store/useSessionRuns.js`, minus 319; messages to a working session (#505) added five), session/SSE state machine only |
| **Shell** | since P4 there is exactly one shell: the dockview dock (`src/workspace/`); the sixteen-tab DockPanel and `panes.ts` (removed) are deleted. Escape hatch if a saved layout breaks: the boot restore degrades to the default preset; `localStorage.removeItem('cd-layout-v1')` resets by hand |

### Progress log (P0 steps, newest last)

| Step | Result | Gate |
|---|---|---|
| Rescue sheet + restore tag | done | — |
| `ui.jsx` + `chrome/ErrorBoundary.jsx` (main.jsx updated) | done | build · 91 tests · lint |
| `chrome/Login` · `Sidebar` · `AgentStrip` · `StatusFooter` | done | build · 91 tests · lint |
| `cards/chatCards.jsx` (6 chat cards) | done | build · lint |
| `store/useFileWorkspace.js` · `panels/Explorer` · `Editor` · `Chat` · `Prompt` | done | build · 91 tests · lint |
| `panels/dock/*`: Terminal, Notes, Artifacts, ModelsConfig (removed), Planning, Standards, Diff | done | build · 91 tests · lint |
| Remaining dock bodies inline (Graph, Output, Waterfall, Trace, Cost, MCP, Renders, Processes, Memory) | **deliberately left in `DockPanel` — see below** | — |
| `DockPanel` reduced to a shell | partial (7 extracted of 16 bodies) | — |
| **P0 COMPLETE** — move-only refactor landed | done | build · 91 tests · lint |
| #227 fix: `Processes` tab was missing from `tabs` (body unreachable) | done | build · 91 tests · lint |
| #228 fix: `Memory` tab polled but had no body branch | done | build · 91 tests · lint |
| #229 perf: Memory list capped at newest 200 (15.8k → 2.2k DOM nodes) | done | build · 91 tests · lint · DOM count |
| #230 fix: composer placeholder now says *why* it is disabled | done | build · 91 tests · lint · live DOM |
| `tools/ui_smoke.py` — Playwright gate walking all 16 dock tabs | done | exit 0, 16/16 tabs |
| #231 fix: dock poll errors surfaced on every tab (one banner, not per-tab keys) | done | build · 91 tests · lint · smoke exit 0 |
| #231 gate: smoke now fails on `/api/` 5xx and on that banner | done | smoke exit 0, 0 5xx, 0 banners |
| #233 review fixes: dead `/artifacts` poll removed (could blank a healthy panel), helpers moved to `pollErrors.ts` + 11 tests, `verdict()` no longer KeyErrors on a partial report | done | build · 102 tests · lint · ruff · mypy · pytest 796 · smoke exit 0 |
| **P1 START** — `dockview-react@8.6.1` installed (exact pin) | done | install 8.6.1 / dockview 8.6.1 |
| P1 `workspace/catalogue.ts` — 5 panels + `DEFAULT_PRESET` placements | done | 13 vitest tests, red-verified (forward reference fails 2) |
| P1 `workspace/Workspace.jsx` — shell, five panels, watermark reset | done | build · 115 tests · lint |
| P1 geometry fix — `initialWidth` left the editor at 115 px; `pinSizes()` after one frame | done | gate records widths 256/208/652/384, Monaco 634 → 460 → 634 px (narrowed and restored; the hidden-panel path is NOT covered — see below) |
| P1 `index.css` — `--dv-*` mapped onto `--ss-*` tokens | done | visual (screenshots inspected) |
| P1 `App.jsx` — `?layout=dock` flag + prop bags shared by both shells | done | build · lint · classic smoke 16/16 |
| P1 gate — `tools/ui_smoke.py --layout dock` + `data-panel` seam + Monaco reflow check | done | dock smoke exit 0, 5/5 · 23 gate unit tests |
| P1 gate fixes — scoped banner selector (the descendant-only form found nothing of the root shape, so a failing panel read as clean); `expected_entries` no longer falling back to a number the walk agrees with by construction; `_no_readme_reason` separating a failed sessions fetch from an empty workspace; `playwright` imported inside `run()` so the gate's own tests cannot silently skip | done | pytest 807/1 skipped · dock 5/5 · classic 16/16 · 23 gate unit tests |

`App.jsx` was ~1500 lines at P2 (historical): `DockPanel` (tab shell + the 9 inline bodies) and `App`
(session/SSE state + layout). Eight of those nine bodies (Graph, Output, Waterfall, Trace,
Cost, MCP, Renders, Memory) read `DockPanel`'s single shared poll (`data`, `setData`;
`selRun` belongs to Output and Waterfall only). Only **Processes** is inline for a different
reason: it renders the `processes` prop from App's own 3 s poll. **Memory** is the ninth —
*added* inline by #228, and it polls like the rest. (Two earlier drafts of this paragraph got
the count wrong; this one was checked against the branches in `DockPanel`.) Extracting a
move-only component would mean threading those props through more files — work that P2's
data store deletes again. They are left inline on purpose and move in P2, when each panel
gets its own subscription.

If a step is in doubt, `git log --oneline -20` shows which extraction commits landed; everything
above is one commit per row.

## 2. What is being attempted

Roadmap **R59** / tech design **#1** / design decision **#94**: replace the hard-coded
five-zone flexbox UI with a dockable-window workspace (`dockview-react`), so users can put
panels anywhere.

- **P0 (complete)** — pure move-only refactor: split the 3288-line `frontend/src/App.jsx`
  into `src/chrome/`, `src/panels/`, `src/cards/`, `src/store/`. **No behaviour change.**
  Exit gate: `npm run build` clean, `npx vitest run` 91/91, `npm run lint` clean, UI
  visually identical. Landed at 1337 lines (historical — that count is P0's, not
  today's); the 9 data-coupled dock bodies stay inline
  until P2 (see the note after the progress log).
- **P1 (complete, #236)** — the dockview shell behind `?layout=dock`: five panels (`nav`,
  `explorer`, `editor`, `chat`, `diff`) built from `workspace/catalogue.ts`, themed from the
  StyleSeed tokens, reached by query flag so the classic layout stays the default. Exit gate:
  build · 115 tests · lint · classic smoke 16/16 · dock smoke 5/5 with Monaco reflow
  measured (634 → 460 → 634 px). Deviation recorded: no `onDidVisibilityChange` hook on
  `CodeEditor` — the gate proves `automaticLayout` reflows a *mounted* editor when its
  container changes. It does **not** prove the hidden-then-revealed case: dockview's
  `DockviewPanelApi` omits `setVisible` and its group headers ship no actions, so hiding a
  panel needs P3 UI before a gate can test it. Do not read this as covered.
- **P2 (complete, #243)** — all twenty catalogue panels in the dock shell; store-backed panels read one visibility-gated `sessionData` store (2 s tick, `document.hidden` pause, per-topic error capture, mount-parity first fetch) instead of per-tab polls; dock walk opens and checks all 20. Known limits: Graph keeps a per-tab effect (fetch keyed on `activePath`); `/sessions/{id}/diff` is ~14 s server-side on long-lived sessions; App's footer-level processes poll still runs in dock mode alongside the store's processes topic.
- **P3 (complete, #244)** — layout persists to `cd-layout-v1` (debounced 400 ms saves off `onDidLayoutChange`); defensive restore (unknown panels stripped from `panels`/grid/floating/popout; corrupt, future-version or empty saves fall back to the default preset with a dismissible `data-layout-notice`); shipped presets default/debug/review/watching (placements, invariant-tested) plus user-saved presets (serialized, restored via `fromJSON`); command palette on `Ctrl+Shift+P`/`Ctrl+K` (show/hide, move, float/dock, presets, save-as, reset) replaces the P2 `+ Title` panel bar — the dock walk now opens panels *through the palette* (REQ-5 proven end-to-end). Persistence probe: `.scratch/p3_persistence_probe.py` (untracked) 9/9 — palette move survives reload, review preset round-trips, corrupt layout falls back with notice, palette reset works. Honest limit: the reload proof mutates via palette commands, not a mouse drag; dockview's own drag internals are not re-proven. `Ctrl+K` intercepts the bare chord (Monaco chord conflicts, not remapped).
- **P4 (complete, #245)** — popout windows via `api.addPopoutGroup` over `/popout.html` (palette "Pop out <panel> to a window" / "Dock <panel>" back; blocked popups surface a notice; probed in `.scratch/p4_popout_probe.py`, which caught `show:` landing new panels inside a popout — fixed); the classic shell is deleted (flag, flex JSX, sixteen-tab DockPanel, `panes.ts` (removed)) and the dock shell is the only shell. Not done, by scope: per-project layouts, float/popout geometry memory, drag-to-popout re-probe.
- **Rollback since P4** is git-level (revert the P4 commit); the `?layout=dock` escape hatch no longer exists because there is no second shell. A broken saved layout still degrades to the default preset at boot; `localStorage.removeItem('cd-layout-v1')` resets by hand.
- **R64 (complete, #246)** - the `nav` panel carries a "Panels" list (R64): every catalogue panel except itself, open state via `panelListFor(openIds)` + dockview `onDidAddPanel`/`onDidRemovePanel`, click shows through the palette's own `runCommand('show:...')` (one placement policy) or focuses an open panel. The dock gate clicks the Waterfall row end-to-end (`sidebar_panel_open` report key, verdict-checked).

P0 is safe to abandon at any moment: nothing is deployed, nothing is pushed until the
gates pass.

## 3. Restore — pick the smallest action that fixes the problem

```powershell
# 0. TRIAGE FIRST — what actually changed?
cd G:\pydantic
git status --porcelain
git diff --stat

# 1. Abandon uncommitted refactor work, keep the tree at the restore tag
git reset --hard pre-r59-p0

# 2. Undo a committed-but-bad P0 step, keeping history honest
git revert <bad-sha>          # preferred: published history is never rewritten

# 3. Nuclear: force main back to the tag (only if the commits were never pushed)
git reset --hard pre-r59-p0
git tag -f pre-r59-p0 0c2e58e  # keep the tag pointing at the known-good commit
```

The UI is served from `frontend/dist`, which is **gitignored** — a `git reset` restores
sources but *not* the bundle. Always rebuild:

```powershell
cd G:\pydantic\frontend
npm install     # only if node_modules is missing/corrupt
npm run build   # rewrites dist/ from src/
```

Then **restart the server** (the running process holds the old bundle in memory):
`start-codingdude.bat`, or `uv run codingdude serve`. Confirm `GET /health` reports the
expected `version` / `git_sha`.

## 4. Verification — run all four before believing anything works

```powershell
cd G:\pydantic\frontend
npm run build      # must exit 0; watch for a chunk-size or unresolved-import warning
npx vitest run     # must be 175 passed (no test imports App.jsx — they cover pure helpers)
npm run lint       # eslint src, must be clean
```

Backend is not in scope, but if you touched anything shared:

```powershell
cd G:\pydantic
uv run pytest -q
uv run ruff check src tests
uv run mypy
```

**Machine-checked parity (do this first — it catches what the build cannot).** No vitest file
imports `App.jsx`, so a moved component that renders *nothing* still builds clean. The smoke
gate drives the real bundle in Chromium and walks every catalogue panel, failing on an
ErrorBoundary crash, an uncaught page error, an unexpected console error, a missing panel,
`DOCK_PANELS` drifting from the catalogue in `workspace/catalogue.ts`, a non-OK `/api/sessions` response, any
`/api/` response with a 5xx status, a tab showing the dock's "could not load this tab"
banner (#231), or — when
the workspace has a session — a tab still showing the "select a session" placeholder:

```powershell
cd G:\pydantic
uv run python tools\ui_smoke.py --shots .scratch\shots   # the dock shell (only shell since P4)
```

Exit 0 = every check passed; a JSON report of per-tab findings prints either way. It does *not*
judge content: `chars` and `width` per panel are recorded, so a tab stuck on "loading…" still
passes — that is what the screenshots and the manual pass are for. It needs the `playwright`
dev dependency plus `playwright install chromium`. Rebuild `frontend/dist` first or you are
testing the old bundle.

The gate is the P1+ gate: it loads the app, waits for the explorer's file rows (it
shows a "no session"/"loading…" placeholder until the session binds *and* `/sessions/{id}/tree`
resolves, so without the wait a slow fetch reads as a missing `README.md` — one run recorded 17
chars for Explorer, i.e. header plus "loading…", and the Monaco step called that a missing file),
checks the `DOCK_PANELS` (the whole catalogue, 20 entries since P2; the five preset
panels' tabs exist on boot, the rest are opened through the command palette via
`Ctrl+Shift+P` → "Show <title>" since P3 replaced the panel bar; since R64, Waterfall is opened by the sidebar's panel-list row instead, proving that path too) against
`workspace/catalogue.ts` (a title mismatch, or a catalogue
panel the walk never visits, fails the run), asserts each panel root marked `data-panel="<id>"`
has a non-zero bounding box — recorded as `visible`, and a geometry check rather than CSS
visibility: a scrolled-away element still has one — and records each panel's width. It reads that
panel's own #231 banner with a "root or descendant" selector, because a panel's banner
can *be* the panel root (`data-panel` and `data-poll-error` on the same div) or nested
in its body (the store panels' `TopicPanel` does this) — a descendant-only search looks
scoped-correct while matching nothing — which is how this gate once
passed a failing panel. The descendant form is the live shape since P2; the
root form is kept as tolerance. A tab in the tab bar
proves a tab exists, not that its body rendered; the geometry and the recorded text are what make
that difference visible. It then opens `README.md` in the
editor to confirm Monaco re-lays-out when the viewport changes. The hidden-then-revealed
variant is **not** covered — see §2 — because this smoke does not drive the palette's Hide commands. Its
verdict has unit tests (`tests/test_ui_smoke_verdict.py`, 25 — 24 verdict branches plus the R64 probe-presence pin) because a gate nobody exercises
is a gate nobody knows works.

**Manual parity check (the last gate).** `npm run build` + the smoke gate passing does not
prove the UI looks *the same*. Load the app and confirm layout visually: login card · sidebar
projects/sessions · explorer tree · editor tabs + save/reload/diff · agent strip · chat +
prompt row · every dock tab renders (Diff, Graph, Planning, Artifacts, Notes, Renders,
Terminal, **Processes**, Output, Waterfall, Trace, Cost, **Memory**, MCP, Config, Standards —
all 20 catalogue panels) · status footer. The smoke gate writes one screenshot per tab, which
is usually enough to eyeball this. The five preset panels should be
nav 256 px · explorer 208 px · editor + diff stacked in the middle · chat 384 px, i.e. the
classic arrangement with draggable splitters. Those are the widths the preset requests, and the
gate records the panel roots landing on them (`tabs[<title>].width`), with the middle column
taking the remainder (~652 px). Nothing asserts a width — `pinSizes` calls `setSize` per column
and each call redistributes the remainder — so compare against the recording and treat a few px
either way as normal. An earlier draft of this paragraph quoted 250/215/650/385 as gate output;
the gate does not reproduce those numbers.

## 5. If the UI is blank / crashed

`ErrorBoundary` (now `src/chrome/ErrorBoundary.jsx`) shows the stack trace on screen — read
it first. A blank page with a console error almost always means one of:

1. **A component was moved but a stale import remains** — `grep` the old name across `src/`.
2. **`frontend/dist/` is stale** — rebuild; a stale bundle after a source move is the single most
   likely false alarm.
3. **A named export went missing** — `App.jsx` imports from each new module; check the
   import list at the top of `App.jsx` against the exports in the moved file.
4. **The app shows "loading workspace…" forever** — the dock shell is a `React.lazy`
   chunk; a stale `frontend/dist/` can leave `index.html` pointing at a bundle that requests
   a chunk the server no longer has. Rebuild.

## 6. Environment facts (do not re-derive these)

- OS Windows 11; shell is **PowerShell** — `&&` is a syntax error, use `;`.
- Project dir is `G:\pydantic`; `cd /g/pydantic` fails. `cd frontend` from the repo root works.
- Python tooling is venv-scoped: `uv run pytest` / `ruff` / `mypy`. Never assume global PATH.
- Frontend is Vite + React 18.3.1, Tailwind v4, vitest 5. `node_modules` is present.
- `frontend/dist` is gitignored and served from disk by the Python server.
- No test imports `App.jsx`; the 175 vitest tests exercise `src/*.ts` pure logic only. So the
  refactor cannot be caught by tests — **the build + manual parity check are the real gate.**

## 7. Traps that have bitten before

| Trap | Reality |
|---|---|
| "Edit reported success" | Verify every edit with `grep`/`Select-String` before moving on. Silent non-persistence has happened repeatedly in this repo. |
| **Writing a claim you did not execute** | Six consecutive commits had a reviewer find a claim the code did not support: an invented banner shape, a "hide the editor" step that hid nothing, geometry the gate never recorded, `1439` vs a measured `1488`, two filenames that were different files. Cause is always the same — the narrative is written from the diff, in the same pass, so nothing contradicts it. **Rule: every claim about behaviour, measurement or absence carries its probe** — the command and its output, pasted next to the claim, or the word *unverified*. Prose about *why* something happened is the highest-risk form and needs the most evidence. `uv run pytest -q tests/test_claim_check.py` now enforces the arithmetic half (paths, `path:LINE` references, commit refs, line counts) over the living docs, and all six checks over commit messages — the sixth (R62) being this row's own rule, made mechanical: a failure-mode sentence without `[probe: ...]` or *not yet verified* fails the check. What stays human: whether the probe actually ran, and any prose without one of the verbs. |
| PowerShell `Set-Content` on a repo file | Round-trips through cp1252 and adds a UTF-8 BOM: em dashes become mojibake and every line's bytes change. It has corrupted this file once. **Use `edit_file` only**; to restore, `git checkout -- <file>`. |
| Parallel `edit_file` calls on the same file | They race and one edit is silently lost. **Edit one file at a time, sequentially.** |
| A `git worktree` inside the repo | Lane worktrees (`.codingdude-worktrees/longrun-*`) are run work-products and stay after a long-run by design. pytest used to collect their copied `tests/` and die with ~105 `import file mismatch` errors, which looks like a broken suite rather than a stray directory; `norecursedirs` now carries `.*` so any dot-dir worktree stays out of collection (#306 follow-up). A stale worktree from a dead session can still be removed by hand: `git worktree remove --force <path>` + `git branch -D codingdude/<name>`. |
| PowerShell `&&` | Syntax error. Use `;`. |
| Push exit code 1 | Usually PowerShell flagging git's stderr progress line — check `git status` / `git log origin/main` before assuming failure. |
| Mojibake in output | Often a PowerShell console artefact, not the file. Verify bytes before "fixing" UTF-8. |
| Bulk edits via python/shell | **Not permitted** without explicit user approval. Use `write_file` / `edit_file`. |

## 8. Where the plan and decisions live

- `ROADMAP.md` → **R59**
- Planning DB → tech design **#1**, design decision **#94**, ticket **#226** (P0), ticket **#236** (P1), **#243** (P2), **#244** (P3), **#245** (P4)
- `code-design.md` → §R59 (P0 structure) and §R59 P1 (the dock shell: decisions, evidence, deviations)
- Artifact `R59-workspace-design` (rendered design + mock)
- This file — **update section 1 and 2 at every milestone**, so a successor never has to
  reverse-engineer how far the refactor got.
