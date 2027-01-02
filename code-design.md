# Code Design Notes

## #212 — user-defined providers (any OpenAI-compatible endpoint)

**Problem:** provider names were hardcoded (deepseek/zai/github) in config,
API, verification, and UI; users could not add providers or select between
them at runtime.

**Design:**
- `ProviderDef` (config.py): `{api_key?, base_url?, env_var?}`; stored as
  `[providers.<name>]` tables in config.toml; legacy string shorthand kept.
- Key resolution: `provider_effective_key(name, def)` — env var
  (`env_var` or legacy name or `<NAME>_API_KEY`) wins over stored `api_key`;
  `apply_provider_keys` setdefaults it into the environment at load.
- Model resolution (`engine._model_from_name(name, base_url, providers)`):
  1) prefix matches a provider def with `base_url` → `OpenAIChatModel` on
     `AsyncOpenAI(base_url)` (works for any OpenAI-compatible API);
  2) `zai:` + `fallback_base_url` → dedicated ZaiModel (coding-plan endpoint);
  3) else pydantic-ai `infer_model` (all native providers).
- Validation relaxed: any `x:y` model ref is accepted (ModelLineupIn).
- API: `models_payload` adds `provider_defs` (base_url/env_var, no secrets)
  and `provider_prefixes` (suggestion list); `save_provider_keys` accepts
  per-entry string (key), table (full def merge), or null (delete);
  SECRET_MASK sentinel contract unchanged. `/models` also returns
  `provider_prefixes` for the run composer.
- Verify: generic per-provider smoke against its base_url; legacy trio keep
  default endpoints; no-base_url providers report `ok: null` "not tested".
- UI: Config tab renders dynamic provider rows (key/base_url/env_var,
  clear/remove) + add row; lineup fields get a provider-prefix datalist;
  run composer model selector now sends real `provider:model` strings
  (previously sent slot names, which never resolved).

**Impact:** config.py, engine.py, worker.py, server.py, App.jsx, README.
Config loads per run — provider changes apply from the next run, no bounce.

**Fail-safe:** unknown provider-table shapes warn+skip; bad PUT payloads are
validated before any write; `provider_effective_key` falls back to
`'not-set'` key so construction errors surface at run time, not boot.

## PRDs & Tech Designs — general planning docs (DB-backed, UI-surfaced)

**Problem:** planning surface had roadmap/tickets/decisions but no
requirements (WHAT/WHY) or technical-design (HOW) artifacts; agents jumped
from conversation straight to tickets.

**Design (user-chosen: DB-backed like tickets, surfaced in web UI):**
- Schema (db.py, additive): `prds` (status draft|active|delivered|sunset) and
  `tech_designs` (status draft|approved|delivered|superseded, optional `prd_id`
  FK-ish link for requirements traceability). Both workdir-scoped.
- RoadmapStore: list/create/update/delete for prds + designs; constants
  PRD_STATUSES / DESIGN_STATUSES.
- Agent tools (build_roadmap_toolset): create_prd/read_prd/update_prd,
  create_tech_design/read_tech_design/update_tech_design; list_planning now
  shows PRDs and Tech designs sections. Approved designs are superseded,
  never rewritten (tool docstring states this).
- Server: GET /planning returns prds+designs; POST/PUT/DELETE
  /planning/prds[/{id}] and /planning/designs[/{id}], mirroring decisions
  endpoints (422 on bad status, 404 on unknown id).
- Frontend: Prd/TechDesign types + api methods; Planning tab gets PRDs and
  Tech designs sections with status selects and add-kind options.
- Skills (general, in .codingdude-seed/skills): `prd` (WHAT/WHY doc,
  REQ-<n> numbering, mandatory Non-Goals + Open Questions, feeds roadmap/
  tickets) and `tech-design` (HOW doc, REQ traceability table, alternatives,
  supersedes-not-rewrites, hard trade-offs still go to record_decision).
  Positioned explicitly against to-spec/grilling/grill-with-docs.

**Impact:** additive schema for `tech_designs` (CREATE TABLE IF NOT EXISTS — no
migration needed). The status CHECKs are no longer purely additive: #351 widened
the `prds` one and #352 the `tech_designs` one, and SQLite cannot ALTER a CHECK,
so `_migrate` rebuilds each table in place through one shared seam (see the R95
section below). /planning response gains two keys (frontend tolerates absence via
optional chaining); no existing tool signatures changed.

## GitHub issue auto-mirror (R53) — convention enforced in code

**Problem:** the dual-logging convention (local planning item first, then a
mirrored GitHub issue) lived only in agent memory/skills; sessions drifted
and backfills were needed repeatedly.

**Design:** enforcement moved into the store, not agent discipline.
- `gh_mirror.py` (new): `GitHubMirror` — best-effort `gh` CLI boundary.
  Availability probed once per process per workdir (gh on PATH, github.com
  origin remote, gh auth ok), cached at class level. `create_issue` parses
  the issue number from the returned URL; `close_done` closes as completed
  and applies the green `done` label (label ensured once). Every failure
  logs one line and returns None/False — never raises, never blocks.
- `db.py`: additive `gh_mirror` mapping table (workdir, kind
  ticket|roadmap, local_id, issue_number) so closes reach the right issue.
- `roadmap.py`: `RoadmapStore(db, mirror=None)` — create_ticket and
  create_roadmap_item (DB rows) mirror on create; update_ticket/update_
  roadmap_item mirror-close on `done`. The agent toolset md-path
  (ROADMAP.md items) mirrors too, keyed by R-id. Single choke point covers
  agent tools, server endpoints, and execution.py ticket closes.
- `config.py`: `[planning] github_mirror` (default true) disables the
  mirror entirely.

**Impact:** additive schema + new module; no existing tool signatures
changed; local writes unaffected when gh/GitHub is unavailable (skips with
one log line). Tests mock the gh boundary (FakeMirror) — no network.

## Docker install-path verification (R56)

**Problem:** setup scripts (`setup-codingdude.bat`, `gates.bat`) were only
ever exercised on the dev Windows machine; unverified whether the pinned
lockfile, package build, frontend build, home seeding, and server boot all
work from a bare machine.

**Design:** `docker/Dockerfile.verify` — python:3.12-slim + uv + Node.
Build: `docker build -t codingdude-verify -f docker/Dockerfile.verify .`
(context trimmed by `.dockerignore`: no .git, caches, .venv,
node_modules, dist, DBs, logs). Installs the Linux equivalent of setup:
`uv sync --frozen`, then `npm ci && npm run build`; boots
`codingdude.cli serve`. Gates (ruff/pytest/mypy) run
interactively (`docker run codingdude-verify uv run pytest -q`) because
full pytest OOM-kills the default docker build sandbox. Semgrep is not
installed in the image, so the in-container security gate runs in its
degraded bandit/regex mode (as setup-codingdude.bat warns when semgrep
is absent).

**Verified findings (2026-10):**
- `uv sync` needs the full source (incl. README.md) — no pre-source
  dependency-only layer is possible with the uv-build backend.
- ruff clean; mypy reports 2 Linux-only typeshed false positives
  (restart.py Windows `creationflags`, code correctly `os.name`-guarded).
- pytest: 765 passed / 9 failed / 7 skipped — all 9 failures
  platform-specific (docker CLI absent in container, `gh` stub path,
  Windows process-tree semantics in restart/run-captured tests).
- Server boots on Linux, seeds `~/.codingdude`, `/health` ok (v0.4.0),
  serves the freshly built UI (logo + JS/CSS assets 200). Server binds
  127.0.0.1 by design, so health is checked via
  `docker exec <name> curl -sf http://127.0.0.1:8765/health`.

**Impact:** additive `docker/Dockerfile.verify` + `.dockerignore`; no source
changes. Genuinely Windows-only setup steps (winget gh, github-mcp.exe)
don't apply on Linux by design; codegraph (`npm i -g`) is
platform-independent but was not installed in the verify image.

## Stale artifact expiry (R58) — retiring orphaned choice/spec cards

**Problem:** `ArtifactStore.emit_choice_card` / `emit_spec_block` write a row
with `status='pending'`; the chat card and the Artifacts tab render every
row that is not `answered`. Nothing retires a card when its run is stopped,
crashes, or simply ends unanswered, so dead cards accumulate and reappear at
every boot (7 found on the remote install, 2026-09-28 → 2026-10-10). The
only way to clear one from the UI was to pick a bogus option, which then
wrote a fake answer into decision history.

**Design:** add a terminal state rather than reusing `answered` — a
dismissed card recorded no answer, and inventing one corrupts the audit
trail. Dismissal is **user-driven only**: nothing expires a card
automatically, because silently hiding a question the user has not read
yet is worse than a stale card.
- `artifacts.py`: `dismiss(artifact_id)` → `status='dismissed'` (KeyError on
  unknown id, ValueError if already terminal); `respond()` raises
  ValueError on a dismissed artifact so a stale card cannot be resurrected.
  `feedback()` is unchanged — it already returns None for any status other
  than `answered`, so the agent's replacement sees nothing.
- `server.py`: `POST /artifacts/{artifact_id}/dismiss` (404 unknown, 422
  non-pending), mirroring the respond endpoint. `start_run` deliberately
  does *not* sweep pending cards.
- `App.jsx`: dismiss button on each pending card in the chat column and in
  the Artifacts tab; choice buttons disabled for any non-pending status and
  a dismissed spec block renders its markdown read-only.
- `artifacts.ts`: unchanged — `pendingArtifacts` already filters
  `status === 'pending'`, so dismissed rows never surface in chat.

**Impact:** no schema change (status is a free-text column; the SSE `watch`
loop emits its `answered` delta for any status transition, so dismissal
propagates live). Existing `answered` cards are untouched, and re-answering
an `answered` card stays allowed — only `dismissed` is closed. Not covered
by design: a card is not auto-retired when its worker dies mid-run; the
user dismisses it (or answers it, which still works if the run is alive).

## R59 — Dynamic dockable workspace (P0: frontend decomposition)

**Goal.** Users arrange panels themselves (drag to split/merge/float, popout,
persisted layout). Engine: `dockview-react` 8.6.1, MIT, pinned exactly — see
tech design #1 and design decision #94. P0 is the prerequisite: `App.jsx` was
a 3288-line monolith, and docking needs each surface to be an independently
mountable panel.

**P0 structure** (`frontend/src/`, move-only — no behaviour change):

| Module | Contents |
|---|---|
| `ui.jsx` | `Mermaid`, build constants (`UI_VERSION`/`UI_BUILD`/`UI_SHA`), `shortStamp` |
| `chrome/` | `ErrorBoundary` (imported by `main.jsx`), `Login`, `Sidebar`, `AgentStrip`, `StatusFooter` — the surfaces that stay fixed |
| `cards/chatCards.jsx` | `ToolTimeline`, `EditBlock`, `AskUserCard`, `PendingArtifactCard`, `ApprovalCard`, `PlanCard` |
| `store/useFileWorkspace.js` | shared tab/draft/dirty/diff state |
| `panels/` | `Explorer` (TreeNode + FileTree), `Editor` (EditorPane), `Chat`, `Prompt` |
| `panels/dock/` | `Terminal`, `Notes`, `Artifacts`, `Planning`, `Standards`, `Diff` (`DiffPanel`) |
| `panels/settings/` | `Settings`, `ModelChoice`, `Connections`, `parts` - the Settings screen; its logic is `settingsModel.ts` |

**Why `cards/` groups six components in one file:** they share one lifecycle —
they appear mid-run and settle with the run — and the codebase already
precedent-sets this in `CodeEditor.jsx` (exports `CodeEditor` + `CodeDiff`).

**Deliberate remainder.** `Graph`, `Output`, `Waterfall`, `Trace`, `Cost`,
`MCP`, `Renders`, `Processes` and `Memory` stay inline in `DockPanel`. Eight
of those nine read its single shared poll through `data`/`setData` (`selRun`
belongs to `Output` and `Waterfall` only). The exception is `Processes`, which
renders the `processes` prop from App's own 3 s poll. `Memory` is the ninth —
*added* inline by #228, and it polls like the rest. Extracting them move-only
would thread those props through more files — work P2's data store deletes.
They move in P2, each with its own visible-subscriber subscription. (Two
earlier drafts of this paragraph got the count wrong — first "all eight read
the poll via `selRun`", then "seven read the poll". The branches in `DockPanel`
are the source of truth: eight poll, `Processes` does not.)

**Impact.** `App.jsx` 3288 → 1337 lines (historical: P0's count, not today's) and now holds only `DockPanel` plus
`App` (session/SSE state machine + layout). No API, DB, or behaviour change.
Tests do not touch `App.jsx` (all 91 cover pure `src/*.ts` helpers), so the
gates are `npm run build`, `eslint src`, and a manual visual parity pass —
documented in `RESCUE.md`, which is the recovery sheet for this refactor.
Two pre-existing gaps found during P0 were **left alone by P0 (move-only) and
then fixed under their own tickets**: the `Processes` tab body was unreachable
(`Processes` missing from the `tabs` array — #227) and `Memory` polled
`/memory` with no body branch (plus it was gated on a session it does not
need — #228). Both are behaviour changes, so they are separate commits from
the move-only ones and both got a full build/lint/91-test pass.

**UI smoke gate.** `tools/ui_smoke.py` renders the running bundle in Chromium
and walks every catalogue panel (16 in the classic dock era, 20 since P4), failing on an ErrorBoundary crash, an uncaught page
error, a missing tab, or a leftover placeholder. It exists because nothing in
`frontend/src/*.test.ts` imports `App.jsx` — the build and the tests cannot see
a component that renders nothing. It found two further defects:
`Memory` mapped the entire table (2,144 rows → 15,822 DOM nodes rebuilt every
4s poll; now newest 200 at 2,226 nodes — #229) and the chat composer said
"create or select a session first" whenever disabled, including mid-run when a
session *is* selected (now cause-specific — #230).

**Post-push review fixes (#231 and the gate itself).** Reviewing the pushed
range found the gate weaker than `RESCUE.md` claimed and one more instance of
the #228 class:

- `DockPanel`'s poll ended in `catch { /* transient */ }`, so a failing
  `/usage` or MCP fetch was invisible *and* left the tab on the "select a
  session" placeholder — the exact symptom #228 fixed for `Memory`, still live
  on `Cost` and `MCP`. This is the repo rule "no silent catches" applied where
  it was violated.
- **The first fix for it was too narrow, and the review of the fix said so.**
  It rendered the error only in the shared fallback, so it reached the two tabs
  it named and nothing else: `Diff`, `Graph`, `Trace`, `Artifacts`, `Renders`
  kept stale or empty bodies with no reason given, and `Config`/`Memory` had
  their own keys (`configError`, `memoryError`) that the poll never populated —
  `configError` was reachable only on the no-session path, `memoryError` the
  same. The error was also stamped with nothing but a tab name, so it could
  follow the user to another session. The design is one surface for the *poll*:
  `pollErrors[tab] = {sessionId, message}` written by every failing fetch in
  `DockPanel`'s poll and cleared once per successful poll; a single banner
  renders it for whichever tab is on screen, and `body` is suppressed while it
  shows so a panel cannot pair "could not load this tab" with "loading…"
  underneath. `configError` and `memoryError` are gone, and `ModelsConfig` lost
  its error branch with them. The helpers live in `frontend/src/pollErrors.ts`
  with tests — no vitest file imports `App.jsx`, so anything left inside it is
  untestable by construction.
  What this deliberately does not cover, checked rather than assumed: `Graph`
  keeps `graphError`/`cfgError` for the selected file (they are per-file detail
  in the body, not poll state), and the self-fetching panels — `Notes`,
  `Standards`, `Terminal` — still swallow their own fetch failures and cannot
  reach the banner (#234). "Every failing fetch" would be an overclaim; "every
  failing poll" is what the code does.
  The lesson recorded: fixing the instance a review named is not the same as
  fixing the class, and the class here was "per-tab error state that only some
  branches rendered".
- The gate never failed on `console_errors` (collected, never read), asserted
  the placeholder without knowing whether a session existed (spuriously red on
  a fresh workspace, and it only passed before because this workspace has
  sessions), waited on `networkidle` while an `EventSource` is always open, and
  duplicated the tab list as a second source of truth. It now gates unexpected
  console errors (the designed auth 401 and resource-load failures are
  reported, not fatal), queries `/api/sessions` for the workdir to decide
  whether the placeholder is legal, waits for the dock element instead of
  network idle, and compares `DOCK_TABS` against `const tabs` in `App.jsx` so
  drift fails. The per-tab settle went 900 ms → 2 s: `/memory` is ~800 KB of
  JSON, and a shorter wait photographed "loading…" and called it a rendered
  tab. Review of that fix found the remaining hole: a data tab that failed
  rendered its own error text, which is neither the placeholder nor a console
  error, so a genuine 500 still passed. The gate now also fails on any `/api/`
  response with a 5xx status and on the presence of the dock's error banner
  (`[data-poll-error]`) — one hook and one attribute, rather than trusting each
  tab to look broken in a way the gate recognises.
- **Fixed** (#232): `refreshKey` was declared, passed to
  `DockPanel`, and never read — `setRefreshKey` was never called. Removed
  (commit under #232): the dock refetches on `activePath` and its own 4s
  poll, so the prop was redundant, not merely unread.

### R59 P1 — the dock shell behind `?layout=dock` (#236)

`dockview-react` 8.6.1 (exact pin, `"dockview-react": "8.6.1"`; it pulls
`dockview` 8.6.1, which re-exports `dockview-core`) is now installed and a
second shell renders five dockable panels. The classic flexbox layout is still
the default: `?layout=dock` opts in, so both can be compared in one browser and
rollback is flipping a query parameter.

**Files.**

| Module | Contents |
|---|---|
| `workspace/catalogue.ts` | `PANELS` (the five shipped panels), `DEFAULT_PRESET` (placements), `panelSpec`/`isKnownPanel` |
| `workspace/catalogue.test.ts` | 13 tests: registry integrity, preset references, geometry parity with `PANE_SPECS` |
| `workspace/Workspace.jsx` | `Workspace` shell, the five panel components, preset application, watermark with "Reset layout" |
| `App.jsx` | `USE_DOCK` flag + prop bags shared by both shells |
| `index.css` | `--dv-*` → `--ss-*` theme mapping |
| `tools/ui_smoke.py` | `--layout dock` walk (see below) |

**Decisions and why.**

- **The preset is a placement list, not serialized grid JSON.** `SerializedDockview`
  is an internal shape (grid root, orientation, per-group views) that cannot be
  verified from here; `addPanel` with `position: {direction, referencePanel}` is
  the documented public API. The preset's real invariant is order — dockview
  resolves a reference eagerly, so a forward reference throws at mount — and
  that is exactly what `catalogue.test.ts` asserts. Red-verified: pointing
  `editor` at `chat` fails two tests.
- **`initialWidth` alone did not reproduce the classic geometry.** Read off the
  panels' bounding boxes in a one-off run (the gate recorded no geometry at the
  time): nav ≈497 px, explorer ≈503 px, editor ≈115 px. The new group
  is created by splitting its reference and lands on proportional sizes. Fixed
  by pinning the three fixed-width columns with `group.api.setSize()` one frame
  after the preset is built (`pinSizes`), leaving the flexible middle the
  remainder. The gate now records each panel root's width
  (`tabs[<title>].width`) and reports 256 / 208 / ~652 / 384 in a clean run —
  the preset's requested 256 / 208 / flexible / 384, landed as asked — with
  Monaco's own width at 634 px (98 px before the pin). Nothing asserts a width:
  `pinSizes` is order-dependent by construction, each `setSize` redistributing
  the remainder, so the numbers are recorded for a reviewer to compare against
  and a few px either way is not a regression. An earlier draft of this bullet
  quoted 250 / 215 / 650 / 385 as gate output — a measurement the gate does not
  reproduce, and the reason the width recording was added.
- **The catalogue's minimum sizes are wired, not decorative.** `PanelSpec`'s
  `minWidth`/`minHeight` are passed to `addPanel` as `minimumWidth`/
  `minimumHeight` — `AddPanelOptions` extends `Partial<Constraints>`, read from
  the shipped `dockview-core` typedefs rather than assumed
  (`frontend/node_modules/dockview-core/dist/cjs/gridview/gridviewPanel.d.ts`,
  `interface Constraints`). The path is
  recorded because `node_modules` is gitignored: this claim cannot be re-checked
  from a bare checkout, and a misspelled option in a `.jsx` file is silently
  inert — the exact bug being fixed. Left out, the entries were inert data and a
  docked `nav` could be dragged below the 180 px `PANE_SPECS` clamp the classic
  layout enforces. The matching `max` clamps are **not** wired: tech design
  §4.1's `PanelSpec` declares minimums only, so the upper bounds land with P3's
  constraint pass.
- **Panel data comes from React context, not dockview `params`.** Params are
  serialized into the saved layout, so they cannot carry callbacks or live
  state; React portals keep docked panels inside the provider's tree, so context
  reaches them wherever they dock. Recorded caveat: a P4 *popout* renders in
  another document with its own root and will not see the provider — popouts
  must move these bags into a module-level store first (tech design §4.3/§4.7).
- **`renderer: 'always'` only where state must survive a move** — `editor` and
  `chat`. A useful consequence for the rest: dockview's default
  `onlyWhenVisible` unmounts a hidden panel, so a tabbed-together panel's poll
  would stop while it is hidden without any visibility plumbing — **not yet
  reachable in P1**, where the default preset gives every panel its own group,
  so no panel is ever hidden and `diff`'s 4 s poll runs whenever the dock is up.
  The diff panel keeps its own 4 s poll for now because P1 runs both shells side
  by side and `DockPanel`'s shared poll is not reachable from here; P2 retires
  both into the visibility-gated store, which is when stacking makes the
  unmount-on-hide behaviour do real work.
- **No `onDidVisibilityChange` hook was added to `CodeEditor`** (deviation from
  tech design §4.7, which asked for one). `automaticLayout: true` was already
  set in `baseOptions()`, so the question was whether it actually copes with a
  docked, resizable container — and the gate answers it with numbers: the window
  is narrowed and restored, and the editor's width must narrow with it and come
  back. The assertion is only "narrower than before" and "within 2 px of where it
  started", so 634 → 460 → 634 px is a recording, not a requirement. **The
  hidden-then-revealed case is not covered, and an earlier draft of this section
  wrongly claimed it was.** It cannot be reached from the gate: hiding a panel
  needs either a panel-level `setVisible` — `DockviewPanelApi` *omits* it, only
  gridview panels have it — or a group action to click, and dockview renders
  `.dv-right-actions-container` empty unless the app supplies actions (verified
  live: five containers, none populated). Testing it therefore needs a hide
  control that is P3's to build; until then the honest statement is that
  `automaticLayout` handles a resize of a mounted editor, and the reveal path is
  reasoned-about, not measured. If a future change drops `automaticLayout`, the
  reflow check goes red.
- **Not shipped yet, deliberately:** `sanitiseLayout` (REQ-8's defensive load
  path) — nothing loads a saved layout until P3, so it would be dead code today;
  it lands with the loader that exercises it. Also absent: the remaining fifteen
  panels (P2); persistence/presets/palette/keyboard (P3), *plus* the panel-hide
  control a reveal test needs and the REQ-9 drag proof deferred from P1; popouts
  (P4).
  **REQ-9's drag proof is not satisfied and P1 does not claim it:** the gate
  clicks tabs and measures geometry, but nothing drags a panel or moves it
  between groups, so REQ-4's "state survives a move" is backed by the
  `renderer: 'always'` declaration and a test on the declaration, not by a
  moving panel. The drag → reload → assert run is P3's exit criterion because
  asserting after a reload needs the persistence P3 adds. Reading this as
  "parity proven" would be the overclaim the rest of this section tries to
  avoid.

- **Shared prop bags, and one signal that needed re-wiring.** `AgentStrip`,
  `Sidebar`, `Prompt`, `Chat` and `StatusFooter` are fed from single prop-bag
  objects that both shells spread, so the five surfaces both shells host take
  their props from one object each. That prevents drift on what the bags
  carry, not on the wiring around them: the classic shell still wires
  `workdir`, `activePath`, the artefacts badge and the twelve dock tabs P1 does
  not host, and the dock shell adds its own `data-panel` seam and watermark.
  One behaviour did not survive the move for free: `AgentStrip`'s
  "Review changes →" bumps a counter that the classic shell answers by
  switching `DockPanel` to its Diff tab. The dock shell rendered the same
  button and ignored the signal — a dead control that a superficial parity
  claim would have hidden. `Workspace` now keeps the `DockviewApi` and
  activates the `diff` panel on that counter.

**Theme.** dockview ships sixteen palettes; none of them are ours. Rather than
adopt one, the colour-carrying `--dv-*` variables are re-pointed at the
StyleSeed tokens, so the dock follows `[data-theme]` with the rest of the app
and re-theming stays a change to `index.css`. Specificity is load-order
independent: the override selector repeats the theme class
(`.dockview-theme-dark.dockview-theme-dark`) to outrank dockview's own
`.dockview-theme-dark` rule, since the library stylesheet is imported from
`Workspace.jsx` and can land after `index.css` in the bundle.

**Gate.** `tools/ui_smoke.py` gained `--layout dock`:
`DOCK_PANELS` maps a panel id to its tab title and is checked against
`catalogue.ts` (drift fails, the same anti-duplication trick as `DOCK_TABS` vs
`App.jsx`). Each panel root carries `data-panel="<id>"`, because a tab in the
tab bar proves a tab exists, not that its body rendered — the gate asserts the
panel element exists, has non-zero geometry, and records the text it shows and
its width (`chars` and `width` are reported, not judged: a legitimately empty
panel would make a length assertion brittle, and `pinSizes` redistributes the
remainder, so an exact width would make a flake generator). The expected panel
count comes from `catalogue.ts`, not from
`DOCK_PANELS` — a `DOCK_PANELS` list checked against itself cannot notice a
panel the catalogue added (it can still fail the other way: a stale extra entry
finds no tab and misses the count). The #231 banner takes two possible shapes,
though only one of
them exists in this shell: `DiffTabPanel` returns the banner element *as* the
panel root when its fetch fails. The gate also matches a nested banner — a
comma-joined "root or descendant" selector scoped to the panel id, built from
`POLL_ERROR_SELECTOR` so the attribute is not retyped — as a guard rather than
as coverage: `DockPanel` does nest its banner in its body, but `DockPanel` is
the *classic* shell and is never mounted behind `?layout=dock`. Scoping alone was
not enough: all five panels mount at once, so a page-wide read reports whichever
banner it finds first for every tab, and a descendant-only read finds nothing of
the root shape at all. Both mistakes were real in sequence. The gate reads the
banner's presence, not its text (`""` is falsy, so an empty banner would have
read as clean). The selector string
is pinned by a test; its match behaviour was checked against this app's real DOM
in a one-off probe (not committed — the committed test pins the string only):
`data-poll-error` set on the live diff panel root and counted both ways: the
old scoped descendant form 0 (the bug, on the exact shape `DiffTabPanel` returns),
the comma form 1, a neighbouring panel 0, page-wide 1, and 0 again once the
attribute is removed. `_no_readme_reason` now separates four causes rather than
three: a failed
`/api/sessions` fetch is reported as a failed fetch, not as an empty workspace
(`_record_sessions` stores `sessions: None` there, which `not ...` read as
"no sessions"). It also requires
Monaco to reflow in both directions — narrowed with
the window, restored with it — sampling the same locator three times (node
identity is not asserted: nothing is hidden or moved, so there is no unmount for
it to survive). It does **not** cover the hidden-then-revealed path, for the
structural reason recorded above.
`verdict()` gained three failure branches (`panel_drift`, `visible: false`, a
`monaco` result that did not follow its container), with tests in
`tests/test_ui_smoke_verdict.py` (23 total); red-verified — by deleting the
`visible` check, by making `_monaco_followed_its_container` return `True`, by
unquoting the selector id, and by dropping the failed-fetch branch — each time
watching a test fail. (The quoting pin guards a convention, not validity: an
unparsable selector raises rather than matching 0, and the ids are plain
identifiers, so `[data-panel=diff]` parses. Both were probed against a browser,
not assumed — the first version of that docstring asserted the opposite.)

**Evidence (this session).** `npm run build` exit 0 · `vitest` 115/115 (was 102)
· `eslint src` 0 · `pytest` 802 passed / 1 skipped (was 796; 805/807 once the
gate's own fixes and tests landed, below) · `ruff` and `mypy`
(72 files) clean · classic gate exit 0, 16/16 tabs, 0 unexpected console errors,
0 page errors, 0 `/api/` 5xx · dock gate exit 0, 5/5 panels visible, monaco
634 → 460 → 634, panel widths recorded 256/208/652/384.

**Bundle cost — measured, and over budget until it was made conditional.** The
figure first published here was ≈17.4 KB gzip, taken from two package files
(`frontend/node_modules/dockview-react/dist/package/main.esm.min.mjs` 20,007 B
raw / 4,820 B gzip and
`frontend/node_modules/dockview-react/dist/styles/dockview.css` 159,552 B raw /
12,611 B gzip). That omitted the largest of the
three packages:
`frontend/node_modules/dockview-core/dist/package/main.esm.min.mjs` is 390,319 B
raw / 90,074 B
gzip, and it ships inside the bundle (the chunk carries `dv-dockview`). So the
"17.4 KB against a ~60 KB budget" claim was wrong by 5×, and tech design #1 §5 —
"measure `dist` before/after … reject if it exceeds ~60 KB gzip without a stated
reason" — was never actually run.

Run properly, with a worktree build of `489594f` (pre-dockview) against the
built `dist`:

| Build | entry chunk raw | entry chunk gzip |
|---|---|---|
| `489594f` (pre-P1) | 386,814 | 117,580 |
| P1, static import | 807,083 | 215,732 |
| **P1, lazy import (now)** | **387,694** | **118,022** |

Static import cost every user **+420,269 B raw / +98,152 B gzip** — 1.6× the
§5 budget — including anyone who never passes `?layout=dock`. `Workspace.jsx` is
now `React.lazy`, so the engine lands in its own 419,264 B raw / 97,883 B gzip
chunk fetched only when the flag is present; the always-loaded entry moved by
**+880 B raw / +442 B gzip**, which is the Suspense stub. The §5 limit is met on
the default path and a `?layout=dock` user pays 97.9 KB knowingly.

The earlier note "a dynamic import is the escape if the flag outlives P4" had it
backwards: the flag exists to keep the classic path *free*, so a static import
made the flag pointless for the people it protects.


**Docs deferred on purpose.** Tech design §8 lists a "Arranging the workspace"
section in `docs/USER-MANUAL.md` and a `docs/TECHNICAL-DESIGN-MANUAL.md` §UI
update. P1 is flag-gated and default-off, so a user-manual section would
describe something no user can reach from the UI; both land when the dock
becomes the default (P4) or the moment the flag is flipped, whichever comes
first. Recorded here so the omission is a decision rather than an oversight.

### R59 P2 — the full catalogue and the visibility-gated store (#243)

All twenty panels are registered in the dock shell behind `?layout=dock`, and
the store-backed ones no longer poll of their own accord: a single
`createSessionStore` (module state in `Workspace.jsx`, one scheduler loop per
browser, 2 s tick) fetches only the `(topic, session)` keys that have at least
one subscriber dockview reports visible, pauses entirely while
`document.hidden`, keeps the last successful data beside a failure, and
re-fetches immediately on first subscribe (mount parity with the classic
per-tab poll, which fired on mount rather than at the next tick).

**Files.**

| Module | Contents |
|---|---|
| `frontend/src/store/sessionData.ts` | framework-free store: subscribe/getSnapshot/setVisible/refresh/dispose + `useSessionData` hook |
| `frontend/src/store/sessionData.test.ts` | 14 tests under fake timers: visible-only fetch, hidden-doc pause, unsubscribe stop, error capture, in-flight dedupe, refresh, shared-topic visibility, session-scoped topics |
| `frontend/src/store/sessionTopics.ts` | one fetcher per topic, payload shapes identical to the classic `DockPanel` poll branches |
| `frontend/src/workspace/panels.jsx` | the sixteen new dock panels; bodies are the classic tab bodies, data source swapped |
| `frontend/src/workspace/shellContext.jsx` | context + `useShell` extracted (avoids a Workspace↔panels import cycle) |
| `frontend/src/workspace/catalogue.ts` | 15 new entries; `renderer:'always'` on artifacts/renders/terminal/config/standards |
| `frontend/src/workspace/Workspace.jsx` | store instance, `visible()` gating wrapper, panel bar, extended shell context |
| `frontend/src/limits.ts` | `MEMORY_LIMIT` shared by both shells (was an App.jsx local) |
| `tools/ui_smoke.py` | dock walk now opens all 21 panels from the panel bar and checks each |

**Decisions and why.**

- **Every store panel is visibility-gated, not only `renderer:'always'` ones.**
  P1's note above assumed dockview's default renderer unmounts a hidden tab.
  Measured, it does not: the gate walk reads background tabs' DOM (their
  panels stay mounted), and a four-panel budget probe recorded 31 `/api`
  requests per 10 s — every mounted panel's topic polling. Wrapping every
  store panel in a `visible(topic, …)` HOC that follows
  `onDidVisibilityChange` brought the same probe to 15 per 10 s: the active
  panel's topic plus App's own session-level polls. The probe is
  `.scratch/probe_budget.py`, untracked; the numbers are from this session.
- **`useSessionData` memoizes its subscribe/getSnapshot closures** (`useCallback`
  on `[store, topic, sessionId]`). A fresh arrow per render makes React
  resubscribe every render, which with mount-parity fetching became a
  fetch-per-render storm — the bug that first showed as a diff panel stuck on
  "loading…" while `/diff` requests piled up. Found with store debug logging,
  not by reasoning.
- **The "stuck on loading" red herring:** `/sessions/{id}/diff` takes ~14 s for
  the long-lived development session (measured in-browser:
  `.scratch/probe_store5.py`), so the diff panel legitimately shows `loading…` for a
  long time. That is server latency, not a store defect; classic has the same
  latency. A fast-diff endpoint is a separate, unlogged problem.
- **Graph is not a store topic.** Its fetch depends on `activePath`, which a
  `(topic, session)` key cannot express; it keeps the classic per-tab effect
  until the store grows a parametric key. Deliberate deviation from "retire
  the per-tab polls", visible in `frontend/src/workspace/panels.jsx` (`GraphPanel`).
- **The panel bar is a P3 stopgap.** The palette is P3; until then closed
  panels open from a `+ Title` button bar under the dock. It exists because
  P2's exit criterion ("every panel openable") needs a UI path that does not
  arrive until P3.
- **MCP/config mutations refetch through the store** (`store.refresh`) instead
  of each panel re-implementing DockPanel's `toggleServer` data merge.

**Not yet verified / honest limits.** The visibility gating's *unhide* path
(visible → hidden → visible) is unit-tested at the store level but not
exercised in a browser — the gate clicks tabs open, never stacks and hides.
Floating/popout panels are P4. The classic shell is behaviourally untouched:
`DockPanel` keeps its per-tab poll until P4 deletes it (the only classic edit
is the `MEMORY_LIMIT` extraction to `limits.ts`, listed above), so classic
behaviour and its gate are unchanged (16/16, exit 0). Two known duplicates
accepted for now: App's footer-level 3 s `/processes` poll still runs in dock
mode beside the store's processes topic (the footer needs it; retiring it is
P3 scheduler work), and the self-fetching Artifacts panel keeps its own 4 s
poll fallback alongside its SSE push (pre-existing, not store-backed).

**Post-push review fixes** (delegates, both findings verified against code):
the gating wrapper's unmount no longer double-decrements the topic's visible
count — with two subscribers on the `output` topic (Output + Waterfall),
closing one used to stop the still-visible sibling's polls; the wrapper now
syncs through a `countedRef` so each subscriber flips exactly its own flag.
Also: `ProcessesPanel` resets its merged list on session switch (classic
cleared it; the port leaked one project's rows into the next), the MCP
toggle and Trace rewind failures surface through the `data-poll-error` seam
instead of silent catches (the #242 class), the dead `processes` prop
threaded into the shell was removed, a dead `useMemo` import dropped, and
the stale "only the root banner shape exists" / "five panels" claims in
`tools/ui_smoke.py` and `RESCUE.md` corrected.

**Second review round** (two delegates, findings verified in code before
fixing): the first fix for the double-decrement still double-decremented — the
store's `subscribe()` counted visibility (`+1` on subscribe, `−1` on
unsubscribe) *and* the gate counted through `setVisible`, so a subscriber
visible at unmount netted `+1 −2` and starved a shared-topic sibling (Output +
Waterfall both read `output`). Visibility counting now lives exclusively in
the gate: `subscribe()` only manages the subscriber set, the gate's
`countedRef` starts uncounted so the first `sync(true)` performs the count,
and a regression test covers the close-one-keep-one shape. Second regression:
session-dependent topics polled `/api/sessions/null/...` every tick forever on
a session-less workspace (classic returns before starting its polls) — the
store now takes a `requiresSession` predicate (`sessionTopics.ts` exports it;
`config` and `memory` are exempt as session-independent) and never fetches
those keys with a null session, also under test. Remaining #242-class catches
in the ported panels were surfaced: the Artifacts poll fallback and its
`respond`/`dismiss` mutations now set a `data-poll-error="Artifacts"` banner
instead of silently keeping stale state, and Planning's failed `setStatus`
shows in the warning banner instead of being swallowed (`.catch(() => {})`),
with the hard-fail branch carrying `data-poll-error`. Graph's two catches stay
as documented deviations (per-file detail fetches, not poll state). Vitest
131/131 (two new store tests), eslint 0, build clean, dock smoke 20/20 exit 0,
classic 16/16 exit 0.

### R59 P3 - persistence, presets, palette (#244)

The dock shell now remembers its arrangement and every move is reachable
without a mouse. Three pure modules plus one component:

| Module | Contents |
|---|---|
| `frontend/src/workspace/layoutStore.ts` | saved-layout load/save (`cd-layout-v1`, `{v, preset, layout}`), unknown-panel stripping, user-preset store (`cd-layout-presets-v1`), `createDebouncedSaver` |
| `frontend/src/workspace/layoutStore.test.ts` | 19 tests: round-trip, corrupt/version/empty fallback, storage-throwing degradation, strip in grid + floating windows, preset name validation (incl. reserved ids and a `__proto__` round-trip), clear-reads-as-missing, debounce coalescing/cancel |
| `frontend/src/workspace/catalogue.ts` | + `PRESETS` (default/debug/review/watching) as placements, same invariants as `DEFAULT_PRESET` (6 new tests); + `panelOptions(spec)` — the single source of the per-spec `addPanel` option clump (id/component/title/renderer/minimums) shared by the palette's `show:` command and preset application |
| `frontend/src/workspace/commands.ts` + `commands.test.ts` | palette command list + dispatch over a narrowed `CommandApi`; 14 tests pin labels, guards and calls |
| `frontend/src/workspace/CommandPalette.jsx` | `Ctrl+Shift+P`/`Ctrl+K` modal: filter, arrows, Enter; closes after run |
| `frontend/src/workspace/Workspace.jsx` | restore-on-ready (try `fromJSON`, degrade to default preset with a dismissible `data-layout-notice`), debounced save on `onDidLayoutChange`, preset apply (placements or user-preset `fromJSON`), save-as; the P2 panel bar is deleted |

**Decisions and why.**

- **Presets are placements, not serialized JSON** — same reasoning as P1's
  default preset: dockview's serialized shape is internal, a placement list is
  readable and testable. User-saved presets are serialized layouts (that is
  the point of saving), restored through `fromJSON` inside the same
  degrade-to-default guard as boot restore.
- **Unknown-panel stripping walks `panels`, grid leaves, floating and popout
  windows** — panel ids live in four places in the serialized shape; missing
  one would let `fromJSON` throw later and take the whole restore down.
- **`createDebouncedSaver`'s default timer wraps `setTimeout`** rather than
  passing it bare: detached from `window` it throws "Illegal invocation"
  (found by the smoke gate's `page_errors`, not by reasoning).
- **`applyPresetByName` cancels the pending save before mutating** — without
  that, the debounced pre-apply snapshot lands after the apply and resurrects
  the layout the user just left.
- **The smoke gate now opens panels through the palette**, not the deleted
  panel bar — proving REQ-5 (non-drag path) end-to-end and every catalogue
  panel openable, in one walk. `catalogue_panels()` in `tools/ui_smoke.py`
  parses only the `PANELS` array now: P3's `PRESETS` entries carry
  `{ id, title }` in the same file and were counted as a phantom 21st panel.

**Not yet verified / honest limits.** The reload proof mutates the layout via
palette commands, never via an actual mouse drag — dockview's own drag
internals are its code; our persistence contract (mutate → reload → same
panels) is what the probe asserts (`.scratch/p3_persistence_probe.py`,
untracked, 9/9: move survives reload, review preset round-trips, corrupt
layout falls back with notice, palette reset). `Ctrl+K` intercepts the bare
chord; Monaco's Ctrl+K-prefixed chords conflict and are not remapped. Popout
windows, per-project layouts and float-geometry memory are P4.

**Post-push review fixes** (two delegates, findings verified in code before
fixing). One correctness defect: `presetNameValid` accepted shipped preset ids
(`review`, `debug`, …) and the reserved `save-as` verb as user preset names,
which would emit a duplicate `preset:<name>` palette command id and leave the
user's preset unreachable (`presetById` wins on apply) — reserved names are
now rejected, under test. `clearSavedLayout` stores `''` and that used to
reload as `corrupt` (a false "saved layout was corrupt" notice after the
user's own reset); `''` now reads as `missing`. Cleanup, each verified dead
or duplicated first: the never-true `disabled` flag removed from
`PaletteCommand` and the palette render/exec; the per-spec `addPanel` option
clump extracted to `panelOptions` (catalogue) and reused in both call sites;
Workspace's degrade-to-default blocks collapsed into `resetToDefault` (two
call sites; the boot fallback routes through it with a `reasons` map, and
`resetToDefault` takes an optional reason so the `missing` first-run path
stays silent);
`countPanels` renamed `panelIds` (it returns ids); the version-mismatch
notice says "different version", not "newer"; `tools/ui_smoke.py`'s docstring
no longer cites the deleted P2 panel bar. Waived with reasons: committed
persistence wiring (the probe is deliberately untracked; the limitation is
recorded above), coarse keyboard moves (spec-accepted interpretation),
layoutStore's two similar tree walkers (one tested module; refactor risk over
value), saver disposal on unmount (the shell lives as long as the document),
and the uncalled `deleteUserPreset` (P4 preset management needs it).

**Second review round** (two delegates, findings verified in code before
fixing). Two real defects: `loadUserPresets` returned a plain object, so a
preset legitimately named `__proto__` (NAME_RE matches it) hit
Object.prototype's setter on save — the store wrote `{}` while reporting
success and delete could not remove it; the dict is now null-prototype,
under test. And a corrupt/version/empty layout stayed in `cd-layout-v1`,
so the reset notice repeated on every boot — the boot fallback now calls
`clearSavedLayout` (which also makes that helper reachable from
production), reading back as `missing` on the next boot. Cleanup: the
reserved-name test derives its list from `PRESETS` instead of hardcoding
five ids; `CommandApi` lost the `toJSON`/`clear` members nothing in the
commands module calls; `filterCommands`' docstring says "case-insensitive
substring" (it never did word-boundary handling); the catalogue and its
test no longer cite the P2 panel bar; `tools/ui_smoke.py`'s scope note no
longer claims ruff skips `tools/` (gates.bat lints it, R60); the
`PRESETS` import in layoutStore moved to the top; `panelOptions`' mapping
is pinned by its own catalogue test (the extraction was previously tested
only through callers' payloads). Waived: the license-header wording drift
in the P3 files (pre-existing, cosmetic) and `initialWidth: undefined`
keys reaching `addPanel` (dockview ignores undefined; the conditional
spread buys nothing at the call site).

### R59 P4 — popouts + retiring the classic shell (#245)

Popout windows shipped and the classic layout is deleted — the dock shell is
the only shell.

**Popouts.** `api.addPopoutGroup(panel)` (dockview-core 8.6.1, verified from
the installed typings) opens `/popout.html` — a deliberately near-empty page
in `frontend/public/` — moves the panel's DOM into it, and copies the main
document's stylesheets over (verified by reading dockview-core's `PopoutWindow.open`
in the installed package: `document.styleSheets` + `adoptedStyleSheets` are cloned
on load; `styleRoot` is only for shadow roots, which we do not use). The
palette gains `Pop out <panel> to a window` (hidden when the active panel is
already popped out; `Dock <panel>` covers both floating and popout return),
and `onDidOpenPopoutWindowFail` surfaces a dismissible notice (popup blockers
resolve `false`/`blocked`, they do not throw). Probed end-to-end
(`.scratch/p4_popout_probe.py`, untracked: window opens, the cost panel's DOM
appears in the popout document with its tab, and the main window's palette
still works while the popout is open). The probe found one real defect:
`show:` referenced the *active* panel, so showing a new panel while the active
one sat in a popout pulled the new panel into that OS window — `show:` now
falls back to the first grid-resident panel, under unit test.

**Classic retirement.** `App.jsx` renders `Workspace` unconditionally (still
`React.lazy` — the split now buys login-first startup order, not a second
shell); `USE_DOCK`, the classic flex JSX, the classic sixteen-tab `DockPanel`,
the resizable-pane state/`dividerFor`, `panes.ts` (removed) + `panes.test.ts` (removed)
are deleted. The catalogue keeps the classic geometry inline as `GEOMETRY`
(min clamps + the classic default widths, so REQ-7's first-boot proportions
survive without the module); `catalogue.test.ts` pins widths against it. The
smoke gate lost its classic walk (`--layout`, `_walk_classic`, `app_tabs`,
`DOCK_TABS`, `_dock_url` all gone) and runs the dock walk at the bare URL;
`tests/test_ui_smoke_verdict.py` follows (23 tests, `DOCK_PANELS`-keyed).

**Honest limits.** Drag-to-popout (tab dragged out of the window) is
dockview's own gesture and was not re-probed; only the palette path is.
Popout window *position/size* are not persisted (dockview restores popouts in
`toJSON`, but geometry memory was scoped out). Per-project layouts, panel
density and a tab-overflow menu remain unimplemented (phase-4 options, tech
design §4.4/§6). One process disclosure: a first attempt at the mechanical
`PANE_SPECS` -> `GEOMETRY` rename in `catalogue.ts` went through a PowerShell
bulk replace and mojibake'd the file (the known PS 5.1 trap); it was restored
from git and redone with `edit_file`; a later single-file replace in
`catalogue.test.ts` used `[IO.File]::WriteAllText` (BOM-free) and verified
clean, but the no-bulk-edit rule was bent twice — recorded, not repeated.

**Post-push review round 1.** Two delegates over `d8c566f..887f657`; every
finding verified in-place before fixing. Applied: 15 dead DockPanel-era
imports removed from `App.jsx` (685 -> 674 lines) (historical; today 681 after R69 #261 added the reveal-code dispatch); `no-unused-vars` is off in
`eslint.config.mjs`, which is why the gate stayed green — that config gap
stands); stale two-shell / `?layout=dock` / `panes.ts` (removed) prose corrected in
`Workspace.jsx`, `App.jsx`, `panels.jsx`, `sessionTopics.ts`, `waterfall.ts`,
`layoutStore.ts`, ui_smoke.py and test_ui_smoke_verdict.py and RESCUE.md,
whose recovery command still passed the deleted `--layout` flag (it exits 2);
the dead `tab_drift` verdict branch (no writer of that key remains) removed
with its test; the vestigial
`walk =` indirection in `run()` removed; `activeTitle` hoisted in
`commands.ts`; USER-MANUAL no longer claims drag-to-popout (matches the honest
limit above); RESCUE vitest count 115 -> 170 and ticket list gains #245.
Waived: `catalogue.test.ts` comparing `DEFAULT_PRESET` to `GEOMETRY` (it pins
the two constants to each other — meaningful, docstring fixed), the popout
`addPopoutGroup` resolving-false case being panel-side untested (the shell's
notice handler is the seam; no jsdom in this repo), and historical P1/P2
narration in RESCUE/code-design (as-of-then rows, labelled as such).

**Post-push review round 2** (two delegates over `887f657..243d7d2`;
findings verified in-place before fixing). All five round-1 claims held.
Applied: `GraphPanel`'s callgraph-failure guard was a tautology
(`activePath === (data.callgraphPath || activePath)` is always true), so the
stale-error guard never guarded — it now only stamps `graphError` when there
is no successful callgraph for that path; the double-encoded `Â§` in
`sessionData.test.ts`'s header fixed (byte-scanned: the only mojibake run in
tracked source); `shellContext.jsx`'s P4 caveat claimed popouts "will not see
this provider" — wrong in direction, dockview reparents the React-owned DOM
into the popout so context survives (the P4 popout probe rendered
store-backed panels without crashing), and `layoutStore.ts`'s "(and the
popout path)" storage claim removed with it (Workspace uses
`window.localStorage` directly); the "both banner shapes are live" claim in
`ui_smoke.py`/`test_ui_smoke_verdict.py`/RESCUE corrected (the descendant
form is the only live shape since P4; the root form is tolerance, kept so a
future root-shaped panel is still caught); the classic shell's tab count
reconciled to sixteen in App.jsx/RESCUE (the classic gate walked 16/16);
`ui_smoke.py`'s "checks the five preset panels' geometry" → records (nothing
asserts geometry) and its "hide control is P3's work" note updated (the
palette ships Hide commands; the smoke just does not drive them);
`panels.jsx`'s "(P3 follow-up…)" pointer de-staled; RESCUE's second vitest
count 115 → 170, its 16-tab parity list → all 20 catalogue panels, its
hidden-variant reason updated, and its known-good commit bumped. Waived:
`deleteUserPreset` + `createDebouncedSaver().pending()` remaining
production-unused (P4 shipped without preset management; the P3 waiver
stands, narrowed), and the license-header wording drift in the P3/P4 files
(pre-existing, cosmetic).

**Post-push review round 3** (two delegates over `243d7d2..64564d1`; both
found the same two defects, verified in-place). First: round 2's
`GraphPanel` guard fix still read the effect-closure-captured `data`, which
React freezes when the `[sessionId, activePath]` effect starts — so the
guarded condition tested stale state, an older path's failure could still
overwrite a newer path's success, and a switch to an always-failing file
never stamped its error (back to "loading…" masquerading). The test now
lives inside the `setData` updater, reading live `d`. Second: round 2's
"the only mojibake run in tracked source" claim was false —
`sessionData.test.ts`'s own line 1 still carried a BOM plus a double-encoded
em-dash, and `deadcode.py:18` another run; both now byte-fixed (BOM
stripped, em-dash restored; a byte-scan over both files shows zero
`C3 xx`-prefixed mojibake runs). Also: the `fifteen-tab` remnant at the top
of the P4 section reconciled to sixteen. Waived: none.

**Post-push review round 4** (two delegates over `64564d1..9dabc19`; both
found the same blocker). Round 3's live-`d` guard fixed the stale-closure
half but left two holes: switching from a path whose callgraph succeeded to
a path whose callgraph fails on every poll left `callgraphPath` at the old
path, so the guard (`undefined || === activePath`) never matched and the
panel sat on "Analyzing…" indefinitely; and the *success* setter had no
guard at all, so a slow older fetch's success could regress
`callgraphPath` after a newer path's success. Fix: the effect resets the
callgraph state when `activePath` changes (undefined unless the path is
unchanged), and both the success and error updaters apply the same
`d.callgraphPath === undefined || d.callgraphPath === activePath` guard.
Not unit-tested: the repo has no jsdom, so the guard lives only in the
component; the two delegates verified the scenario by reading the guard
against `graphView`'s machine, not by execution. Also fixed: the stale
12-test count for `sessionData.test.ts` (14 since round 2's shared-topic
and session-scope tests), and ROADMAP.md:980's remaining `fifteen-tab`
remnant (sixteen).

## R60 — Claims must be checkable (`tools/claim_check.py`)

**Problem it addresses.** Six consecutive commits carried a written claim the code
did not support, each found by a reviewer after publication. The mechanism was
identical: the narrative was written from the diff, in the same pass as the change,
so nothing could contradict it — `pytest`, `ruff` and `mypy` test code, not prose.

**What it checks, and why exactly that set.** Backticked paths resolve (on disk,
against the tracked tree for bare basenames, by prefix for directory claims);
`path:LINE` lands inside the file; short hex refs name a real commit; "N lines"
beside one named file matches; identifiers appear in tracked source. Deliberately
not checked: test counts (settling those means running the suites, which is
`gates.bat`'s job) and any claim phrased in prose. A check that cries wolf gets
ignored, so the first version's 157 false findings are recorded in the docstring as
the failure mode to avoid.

**Two scoping decisions, each from a defect the first version shipped.**

1. *Gitignored paths are skipped.* `frontend/dist/`, `node_modules/`, `reference/`
   and `.scratch/` are build products and a local library: absent from a fresh
   checkout by definition, present on the author's machine because a build or a scan
   ran. Asserting on them made the check machine-dependent — green locally, twelve
   findings in a clean one. Probe: a `git worktree` of `eb60c3a`,
   `pytest tests/test_claim_check.py` → 4 of 7 documents failed. `git check-ignore`
   decides, queried with *and* without a trailing slash, because a directory-only
   pattern (`frontend/dist/`) matches only the slash form. Fails closed: if git
   cannot answer, the path is still checked, so a genuine missing file is still
   caught on a machine without git.
2. *The identifier check runs on commit messages, not documents.* Prose names other
   people's APIs (`DockviewApi`), planned ones (`sanitiseLayout`) and library
   keywords (`wal_checkpoint`) by design. With documents inside the corpus the check
   could never fire — a symbol written in `ROADMAP.md` vouched for itself, which is
   why it silently passed the exact class of claim it was built for. With documents
   excluded it fires twelve times on correct text. The shape it can settle is a
   commit message claiming "this symbol is mine and I just wrote it". So
   `STRICT_DOCS` covers paths, line references, commit refs and line counts, while
   `--message-file` covers all five. Digit-bearing tokens are not symbols
   (`G0SUN1seqSI` is a run id).

**Impact.** `tests/test_claim_check.py` (47 tests) rides on `pytest`, so a stale
count or a renamed file fails the suite instead of waiting for a reviewer.
`gates.bat` now runs `ruff` over `tools/` too: a new tool outside the linter is a
file that rots. `main` delegates to `run`, so there is one definition of the check
set and its order.

**What it could not do, and what R62 took over.** A claim phrased in prose — "the
step hides the editor" — was invisible to it. That half moved from a `RESCUE.md`
rule into the checker's sixth check under R62 (see below), gated to commit
messages by default: living documents narrate history in prose, and gating them
retroactively would scream on correct text.

## R57 — The database lockup, and where it actually came from

**The reported symptom.** `sqlite3.OperationalError: database is locked` surfacing
mid-run, with the UI wedged. First seen 2026-09-28, again 2026-10-20. The prior
mitigation (`busy_timeout=15000` plus three commit retries) had already shipped and
the report still recurred, which was the signal that the window had been widened
rather than the cause addressed.

**What the harness found.** `.scratch/db_contention.py` drove four concurrency
shapes against the real `Database`. Four connections — the server/worker/CLI/eval
process model — produced a lock after 16.4 s. Four threads on one shared connection
produced corrupted transactions in 0.1 s. A deliberate 17 s lock holder produced two
locks after 16.7 s. Cutting it down (`.scratch/db_minimise.py`) left three load-bearing
elements: `record_usage` alone never failed; `append_messages` alone did; and after
the failure `holder.in_transaction` was `True`, after which a different connection
failed with `database is locked after 16.4 s`.

**Three defects, not one.**

1. *No rollback, anywhere.* Before this fix, `grep` over `src/` found no
   `rollback()` call — today the only one is the guard in `_Connection`. Python's
   `sqlite3` opens a transaction before DML and leaves it open when a statement
   raises, so the doomed transaction keeps SQLite's write lock. Every other writer
   then waits out `busy_timeout` and fails — and because the wedged connection
   belongs to a long-lived process, the lock is never released. This, not the retry
   budget, is the lockup.
2. *Non-atomic sequence allocation.* `append_messages` read `MAX(seq)+1` and then
   inserted, so two concurrent appenders took the same `seq` and the second tripped
   `UNIQUE (session_id, seq)`. The server writes the user turn while the worker
   writes assistant turns to the same session, so those two callers collide by
   design.
3. *One connection shared across the server's threadpool.* A `sqlite3` connection is
   a transaction boundary; sharing it lets two threads commit each other's
   half-written work, and CPython raises `InterfaceError: bad parameter or other API
   misuse` when it notices.

**The fix, and why it sits where it does.** Defect 1 is fixed one level **below**
every caller: `Database` connects through a `sqlite3.Connection` subclass
(`_Connection`) whose `execute`/`executemany`/`executescript` roll back and re-raise.
The alternative — a `try/except` at each write site — would have had to cover the
45 statements in `db.py` *plus* the 58 in the eight modules that reach
`db._conn` directly (`artifacts`, `execution`, `memory`, `planning`,
`projectnotes`, `references`, `roadmap`, `semantic`) — 58 by the `db._conn`
attribute path alone; six more in `references.py` reach the same connection
through a local alias (counted with the commit sites below) — and any new caller added
later would have re-opened the hole. Defect 2 becomes one statement: `INSERT ... SELECT
COALESCE(MAX(seq), -1) + 1`, which computes the sequence under the write lock.
Defect 3 becomes one connection per thread, created lazily through a
`threading.local`, with schema and migration run once on the calling thread.

**The guard had a hole, found by the post-push review of `4a51d26`.** The first
version guarded `execute`, `executemany` and `executescript` but not `commit`,
while `Database._commit` — then the only place that retried — is bypassed by 31
call sites in those eight modules, which call `db._conn.commit()` directly. A
`COMMIT` returning `SQLITE_BUSY` leaves the transaction open exactly as a failed
`INSERT` does, so the reported lockup was still reachable from the write path
that matters most. Retry and rollback now live in `_Connection.commit`, and
`Database._commit` delegates to it, so both paths get them. The layering is
deliberate and the two cannot be split: a rollback inside `commit` combined with
a retry one level up would retry a COMMIT whose statements are already gone,
commit an empty transaction, and lose the write silently. Red-verified by
deleting the override — the direct path then commits without a single retry, and
a failing `COMMIT` neither raises nor rolls back.

**Evidence.** `tests/test_db_contention.py` (3 tests) asserts the user-visible
symptom, plus the mechanism where the mechanism *is* the symptom: a rejected write
leaves `in_transaction` false and another connection can write immediately;
concurrent appends neither collide nor lose rows; a shared `Database` survives four
threads. All three failed before the change (`IntegrityError`,
`OperationalError: database is locked`, `InterfaceError`) and pass after — the third
because two threads interleaved, so it is the weakest of the three rather than a
guaranteed red. Seven commit-path tests sit in `tests/test_db.py` alongside them:
retry-then-succeed, give-up-after-budget, the direct `db._conn.commit()` path,
rollback when a `COMMIT` never succeeds, non-lock `OperationalError` raising on
the first attempt, and two for interrupts — one raised
inside the `COMMIT`, one inside the backoff sleep between retries, both asserting
`in_transaction` is false afterwards. The interrupt cases exist because `commit`
guards `BaseException` for the same reason the statement shims do: a `COMMIT` can
block for the full `busy_timeout`, which is exactly when a Ctrl-C arrives, and the
rollback therefore wraps the whole retry loop rather than each attempt — an
exception raised in the handler would otherwise escape with the write still
locked. `uv run pytest tests/test_db.py
tests/test_db_contention.py -q` runs them in about a second.

The measurements above come from `.scratch/db_contention.py` and
`.scratch/db_minimise.py`, which are gitignored and therefore **not** reproducible
from a checkout — the committed tests are the durable half of the evidence, and the
timings are the record of the diagnosis.

**#239 — server errors reach `logs/server.log`.** Two changes, both in
`src/codingdude/server.py`. The middleware that rewrites `/api/` also catches
unhandled handler exceptions and emits a `REQUEST_FAILED` ERROR record with the
traceback on the `codingdude.server` logger before re-raising — uvicorn's own
"Exception in ASGI application" traceback goes to stdout only, and stdout is lost
once the launching console is gone, which is why past crash investigations found
a `server.log` with nothing but the boot banner. The file-handler setup that
lived inline in `serve()` became `configure_file_logging(log_dir)`, testable
without booting a server (it attaches the handler to the root logger, so every
`codingdude.*` logger persists). Red→green:
`test_unhandled_route_error_is_logged_with_traceback` failed with no
`REQUEST_FAILED` record before the middleware; `test_configure_file_logging_
writes_server_log` failed on the missing function. Known limit, recorded in the
middleware docstring: an exception raised while a streaming response body is
already being sent occurs after the middleware has returned and is not captured.

**What this does not claim.** Two shapes still produce the error and are expected to:
a writer that holds the write lock past `busy_timeout` (17 s in the probe) is by
definition beyond what a 15 s wait covers, and an explicit `BEGIN` on one connection
followed by another connection's commit then a write yields
`SQLITE_BUSY_SNAPSHOT` — immediate, and not helped by a timeout. The second is
latent rather than live: the only explicit `BEGIN` in `src/` is
`Database._widen_status_check`'s `BEGIN IMMEDIATE` (`db.py`), which exists
precisely to hold the write lock across the #351/#352 table rebuild — a
single-connection, startup-time operation, not a second writer racing a commit.
(That sentence used to read "no code path issues an explicit `BEGIN`, verified by
searching `src/` for it"; #351 made it false, and this is the correction.) The production symptom's disappearance cannot be proven
from here; what is proven is that the mechanism which wedged the store is gone and
now has a regression test.


## R61 — chrome-devtools-mcp as a default MCP server

**Structure.** One entry in `_default_mcp_servers()` (`src/codingdude/mcp_config.py`), behind the same `shutil.which('npx')` gate as zai-vision. The Windows `.cmd/.bat` shim handling is one shared branch that rewrites both npx servers' `command`/`args` pairs (codegraph has its own branch, because its command differs) — the duplication is the two arg-lists, not the shim detection. Spawn: `npx -y chrome-devtools-mcp@latest --no-usage-statistics --no-update-checks` — Google's telemetry and update checks default to on and are explicitly opted out.

**Rationale.** Automated browser testing (screenshots, console, network, performance traces) becomes a standard capability instead of a per-project setup step. Not vendored: npx fetches at spawn, so no Apache-2.0 redistribution obligation; NOTICE.md records the dependency.

**Impact.** `ensure_default_mcp` seeds the entry additively — user edits win, and any
spawn/initialise failure is caught by `verify_mcp_toolsets`, which drops the server for the
run with a warning (no run ever dies from it). Absent npx, no entry. Existing installs pick
it up on next bounce via the additive seed. Cost: each run pre-flights a second `npx -y`
process (the first also downloads the package) — accepted, same trade as zai-vision.
Not yet verified: behaviour on a machine without Chrome (whether pre-flight drops it or it
survives to fail at first tool call).

**Verified.** `npx -y chrome-devtools-mcp@latest --version` → 1.12.0; seeded entry inspected live (cmd wrapper + both flags); tests in `tests/test_mcp.py` (seeding with flags, absent without npx).

## R62 — Claim gate: failure-mode prose must carry probe evidence (#241)

**Problem.** The R60 half of the claim gate settles arithmetic (paths, refs,
counts). The four other findings in the six-commit pattern were sentences about
what happens when something goes wrong — "silently returns 0", "can't miss a
banner", "hides nothing" — written from the diff, never executed. R60 recorded
that half as a human rule; this makes it mechanical.

**Design.** `check_failure_modes` in `tools/claim_check.py`: a sentence
containing a failure-mode verb (`raises`, `silently`, `can never`, `cannot miss`,
`can't miss`, `always`, `unreachable`, `hides`, `prevents`, `guarantees`) must
carry a `[probe: ...]` annotation with at least one non-space character inside
the brackets, or contain `not yet verified`; anything else is a finding. The verb
list is small on purpose — a check that fires on ordinary prose gets ignored.
Scope: on by default for `--message-file`, opt-in (`--failure-modes`) for
documents, and the two defaults are per-source so mixing a message file with
documents in one run does not leak the strict default onto the docs.

**Four holes found by the post-push review, each red-verified before fixing.**
Empty `[probe: ]` counted as a vouch; a probe on a neighbouring bullet vouched
for the claim on the previous line (bullets are separate claims, so sentence
splitting now breaks on any newline, not just blank ones); `pecan never` matched
`can never` (multiword verbs gained word boundaries); and a document named in the
same run as a `--message-file` inherited the message's failure-mode default.

**What this does not do.** The gate cannot force the probe to be honest; it
forces the author to choose between naming a command and writing `not yet
verified`.

**Where it was not wired, and is now (R62 follow-up).** As shipped, nothing ran
the checker mechanically — no hook, no `gates.bat` step — so "rejected" meant
"the check fails when the agent remembers to run it". That was the defect, not
the rule: a gate whose trigger is memory is a suggestion. Two wires close it.
`.githooks/commit-msg` runs the checker over every commit message, activated
once per clone with `git config core.hooksPath .githooks`; it invokes the repo's
`.venv` python directly because `uv run` syncs the environment, and it fails
**open** with a warning when no venv exists — stated because a hook that blocks
every commit on a fresh clone is worse than one that admits it did not run. And
`review_gate.claim_check_findings` runs the same checker over both review axes
inside `record_review`, so a failure-mode claim cannot enter the record a push
must carry: the reviewer's objection is answered at the artefact that caused it
instead of after publication. Reused rather than reimplemented, because two
copies of the rule drift apart.

**Ceilings of the wiring, and its evidence.** The hook ships *off* per clone and
`git commit --no-verify` bypasses it. Inside `record_review` the whole check set
runs rather than only failure modes — backticked paths, `file:LINE` references,
commit refs and line counts must resolve too, with symbol checking off because
evidence prose legitimately names things the diff does not contain — and a
checker that exits outside `{0, 1}` is a refusal, never a clean review. Impact:
the full suite and CI are green on the change, and `tests/test_review_gate.py`
gains the refusal, the fail-closed case, and a test that drives the hook through
`git commit` itself.

**Impact.** `tests/test_claim_check.py` 43 → 47 tests; the living-docs sweep is
unchanged (paths/refs/counts only). Shipped in `1560772`, tightened after review.

## R57 addendum — bounding the WAL (#238)

**What.** `db.py` sets `PRAGMA wal_autocheckpoint=256` (≈1 MB, down from SQLite's 1000-page default) and gains `Database.checkpoint_idle()`: past a 4 MB soft threshold it runs `PRAGMA wal_checkpoint(TRUNCATE)` on a dedicated connection with a 1 s `busy_timeout`. The #148 janitor calls it every sweep via `asyncio.to_thread`, so a busy lock can never block the event loop for the worker connections' 15 s. Busy readers surface as `busy=1` in the returned dict (logged at INFO, retried next sweep); a WAL past a 64 MB documented warning ceiling logs at WARNING — growth beyond it means readers pin the log faster than sweeps can truncate.

**Why a second mechanism.** Autocheckpoint (passive) cannot advance past the oldest reader's snapshot; with the pre-#223 single shared connection a pinned snapshot starved checkpoints indefinitely, which is how the WAL reached 25.5 MB in the wild. Per-thread connections (#223) fixed the pinning source; the janitor-driven TRUNCATE bounds the WAL when checkpoints are merely starved — if a reader pins the log indefinitely, TRUNCATE returns busy and the mechanism degrades to logged warnings (INFO on busy each sweep, WARNING past the 64 MB ceiling); it is not a hard bound against a never-releasing reader.

**Impact.** Red-first tests: `test_wal_autocheckpoint_is_bounded`, `test_checkpoint_idle_truncates_when_wal_exceeds_threshold`, `test_checkpoint_idle_skips_below_threshold`, `test_checkpoint_idle_survives_busy_readers` (tests/test_db.py), `test_janitor_checkpoints_idle_wal` (tests/test_run_janitor.py). Full suite 870 passed / 1 skipped; ruff + mypy clean. R57 acceptance is now fully met — the item is closed.

## R63 - surfacing dock-panel mutation failures (#242)

**What.** Notes.jsx gained a `mutError` line rendered through the existing #234 `Failure` seam (`data-poll-error="Notes"`): the keep-for-evals checkbox, add-note, add-project-note, resolve and delete catches all set it (clearing on success), and the checkbox reverts its optimistic state on failure while a failed add keeps the draft. Standards.jsx gained `errors.save` through its `Failure` seam: `saveDirectives`, `startEditSkill` and `saveSkill` are try/caught (a failed skill save keeps the editor open so the body is not lost, and the saved-confirmation only renders after a successful await), and `deleteSkill` now checks `r.ok` before removing the skill from the list instead of filtering unconditionally.

**Why.** Nine mutation paths swallowed failures (`catch { /* transient */ }` or no catch at all), so failed saves looked successful or silently discarded input - logged as ticket #242 during the #234 review.

**Impact / honesty.** Vitest 117/117, build clean, eslint 0 (frontend-only change; pytest/ruff/mypy unaffected). The failure path renders through the same banner mechanism the smoke gate fails on, but the live-browser mutation-failure path itself was not re-probed this cycle - the banner seam was force-probed end-to-end in #234.

### R59 P4 - post-push review round 5 (GraphPanel response ownership)

Round 4's stored-value guards still had a hole, found by both review delegates: the effect-start reset writes `callgraphPath: undefined`, and `undefined` is a wildcard that every path's writer matches, so an in-flight fetch from the *previous* path could land after the switch, stamp `callgraphPath` back to the old path and leave the panel on "Analyzing..." forever - the exact symptom round 4 claimed closed. Round 4's commit message also claimed an `errMsg` import that was never added.

Round 5 replaces inference-from-stored-value with an effect-generation token: each effect run increments `graphRun.current`, every poll-effect fetch write is gated on `live()`, and the effect-start reset is unconditional (which also stops the previous session's graph/trust/cfg bleeding across a session switch with the same path - delegate hole 3). `errMsg` is now genuinely imported from `../pollErrors` and dedupes all five inline error-string copies in panels.jsx. code-design.md line 219's "16 dock tabs" present-tense count corrected. Verification: review-only against the state machine plus vitest/build/eslint; no jsdom, the guard is not executed under test.

### R59 P4 - post-push review round 6 (GraphPanel residuals)

Both round-5 delegates found the token pattern sound but incomplete. Fixed: (a) the CFG function-select fetch is user-triggered and sat outside the effect, so its writes were ungated - it now captures and re-checks the generation token, discarding responses that land after a path/session switch; (b) `structure`/`archmap` were missing from the effect-start reset, so the previous session's architecture map and structure tree bled across a session switch in repo view, silently (the repo-view catch is a bare transient-retry); they are now reset; (c) the callgraph error write ran unconditionally, so one transient poll failure blanked an already-rendered graph for ~4 s - graphError is now stamped only when that path has no successful callgraph; (d) the cfg-list success write cleared `cfg`/`cfgFn` on every 4 s poll, wiping the user's function selection every tick - path changes are owned by the effect-start reset, so the poll no longer clears them; (e) the generation token is bumped before the no-session early return, so a switch to "no session" also invalidates in-flight fetches. Also corrected round 5's note overclaim ("every fetch write" -> "every poll-effect fetch write"; the select-handler fetch was ungated until this round). Known residuals, waived: TracePanel rewind and McpPanel toggle error strings are not session-stamped (a failed mutation error can render under a different session); the dedupe of the errMsg inline form is file-scoped (ModelsConfig.jsx (removed) and sessionData.ts still carry their own copies). Verification: review-only; no jsdom, none of these guards execute under test.

### R59 P4 - post-push review round 7 (cfgError recovery + testable guard)

Both round-6 delegates verified all six round-6 claims and converged on the same residual: round 6 (d) removed `cfgError` from the cfg-list success write along with `cfg`/`cfgFn`, so one transient `/cfg` list failure left the red error rendering for the rest of that path's life - the #231 class again. Fixed: the success write now clears `cfgError` (still not `cfg`/`cfgFn`; a function-level fetch error is transient information and clears on the next successful poll). Also took one Standards nit: the round-6 guard `d.callgraphPath === activePath && d.callgraph` re-implemented graphView's has-a-graph predicate inline, so it was untestable - extracted `hasGraphFor(graph, callgraphPath, activePath)` into callgraph.ts, graphView now delegates to it (logically identical; De Morgan), and the panel's error guard calls it. This closes round 6's "no test at the seam" waiver for clause (c): 4 new vitest cases in callgraph.test.ts cover path-match, empty-node success, cross-path and no-graph. Nits waived: same-generation select races (two rapid function picks can resolve out of order - UX only, state stays consistent); the `run` token name vs the file's agent-run vocabulary (docs call it a generation token; `graphRun` is greppable); the hand-maintained 12-key reset list vs a shared EMPTY_GRAPH const (drifted once, caught by review; initial `{}` is safe because every render read of those keys is path-gated); rounds 5-7 notes sitting after the R63 section rather than inside R59 P4's ladder (placement precedent from round 5). Known residual: the effect cleanup sets `stop` but never bumps the token, so closing the panel mid-fetch still calls setData on an unmounted component (React 18 no-op; pre-existing, flagged by review, not fixed). Verification: vitest 174/174, build clean, eslint 0; guard logic now exercised under test via hasGraphFor.


### R64 - sidebar panel list (discoverability of the dock catalogue)

Problem: P4 left the dock shell with no always-visible catalogue of its panels - the default preset mounts five, the other fifteen are reachable only through the palette, and a user who does not know a panel exists cannot discover it.

Design: the `nav` panel's Sidebar gains a "Panels" section. The list is a pure derivation - `panelListFor(openIds)` in catalogue.ts returns every panel except `nav` itself (the list lives in nav) flagged open/closed from a snapshot of `api.panels`; NavPanel keeps that snapshot fresh off dockview's `onDidAddPanel`/`onDidRemovePanel` events, no polling. Clicking a row calls `shell.showPanel(id)`, defined in Workspace beside the palette context: an open panel is focused via `setActive`, a closed one is opened by running the palette's own `show:` command (`runCommand('show:'+id, api, paletteCtx)`) - the sidebar carries no second placement policy, so the floating/popout reference guard applies to it too. Because the click happens inside nav, nav is the active panel and the show command would dock a new panel *within* nav's group (a tab in the 256 px sidebar column, found by the round-1 review), so showPanel activates the editor first - the same state a user clicking the editor and then the palette produces; with no editor open, the command's own reference logic takes over. Rows carry `data-panel-row="<id>"` and the list `data-panel-list`; hiding stays palette-only (deliberate: one click path, one hide path).

Seams and evidence: `panelListFor` is unit-tested in catalogue.test.ts (worked example: literal id list, open flags, unknown open ids cannot grow the list). The dock gate gained a live probe - `_walk_dock` clicks the Waterfall row and requires `[data-panel="waterfall"]` to mount, recorded as `sidebar_panel_open`; `verdict()` fails on present-but-not-opened (absent is exempt, the `visible`-key precedent, covered in test_ui_smoke_verdict.py), and a source-parse test pins that the walk still writes the key, so deleting the probe cannot pass silently. Waterfall is excluded from the palette walk's Show loop because an open panel's command is "Hide" - keeping it there would run no command and prove nothing about the palette path (the palette show path is therefore proven for 20 of 21 panels, R100's `otel` included). Round-1 review fixes: the editor pre-activation above; the gate's docstring/comments corrected from "every remaining panel from the palette"; ui_smoke.py gained the AGPL header. Live gate: smoke exit 0, 20/20 tabs, probe opened=true. Known limits: clicking the row of a panel that lives in a popout window activates it in the layout but does not raise the OS window (setActive semantics); the expand/collapse toggle is per render session (defaults open, not persisted with the layout).


### R65 - sash affordance (the resize handles nobody could find)

Problem: the user reported the chat "window" as not resizable. A probe (.scratch/probe_chat_resize.py, 2026-10-26) showed the drag itself works - dragging the editor/chat sash moved the chat column 384 -> 280 (clamped at its minimumWidth) -> 480 px and the width persisted across a reload - but dockview's sash is a 4px element whose resting colour this app mapped to `--ss-border` (the same colour as the 1px separator it sits on), whose hover highlight waits 0.5s (dockview's own `--dv-active-sash-transition-delay` default), and whose hit-area skirt ships only under `@media (pointer: coarse)` - touch. With a mouse, the handle was invisible and required hitting an exact 4px strip: a real feature presenting as missing. No dockview API exposes a sash size (checked the shipped d.ts), so the fix is CSS in index.css, not configuration.

Fix (index.css): (a) a ::after skirt expanding the grabbable area by 4px on each side of the bar for fine pointers, mirroring dockview's own coarse-pointer ::before - orientation-matched (dv-horizontal container = column split, bar widened left/right; dv-vertical = row split, top/bottom), and :not() on both spellings of dockview's disabled class so a locked sash stays inert; (b) `--dv-active-sash-transition-delay: 0s` + 120ms duration so the primary-colour highlight appears the instant the handle is under the cursor; (c) the resting colour one step brighter than the border (`color-mix(in srgb, var(--ss-muted-foreground) 35%, transparent)`), findable without being loud. This is a shell-wide affordance: it fixes the chat column the request named and every other splitter with it; no panel code changed.

Seam and evidence: the red-green proof is the dock gate, which is the project's only seam for rendered CSS (no jsdom). `_panel_resize` in ui_smoke.py starts its drag 5px off the sash centre - outside the bare 4px element, inside the skirt - drags 120px left and requires the chat column to widen by at least 60px; recorded as `chat_resize`. Red run against the pre-fix bundle: width_before == width_after == 384, resized=false, exit 1 (every other check green, so the red is attributable to this change alone). Green run after the rebuild: 384 -> 504, resized=true, exit 0, monaco reflow still passing (514 -> 460 -> 514: the resize step now runs before the monaco step, and the reflow assertion is relative, so the narrower editor column does not disturb it). The probe runs before the palette walk opens more panels, because a palette-docked tab sharing chat's group changes what its bounding box means. verdict() fails on present-but-not-resized (absent exempt, the sidebar-probe precedent); verdict tests in test_ui_smoke_verdict.py cover pass/fail/absence, and a source-parse test pins both the probe's call site and the `+ 5` off-centre offset - a centred drag would pass with the CSS gone, since the bare 4px element is grabbable at its centre, so the offset is what makes the probe a test of R65 rather than of dockview.


### R66 - security scan remediation (2025 findings)

Scan (2026-10): bandit (86 findings), semgrep auto (12), npm audit, plus manual review of the surfaces scanners cannot judge (server auth/path handling, frontend XSS sinks). Four real findings, ticketed by risk (#248 HIGH, #249 MEDIUM, #250/#251 LOW) and fixed highest first. Everything else was verified as false positive or already mitigated in source (config.py ShellConfig kwarg collision; roadmap/db/projectnotes SQL with code-controlled identifiers and parameterized values; langs.py importlib from an internal mapping; the server.py Host/Origin/Site/client-IP check is itself the DNS-rebinding+CSRF defense; ws-over-loopback by design; restart.py urlopen to a hardcoded loopback URL; the 78 LOW bandit agent-idiom findings). Accepted trade-off, no ticket: the auth token in the query string (EventSource cannot set headers) - verified it never reaches server.log (uvicorn runs at log_level warning, access logs suppressed).

#248 (HIGH): npm audit flagged dompurify 3.4.8/3.4.15 (under monaco-editor 0.56.0 and mermaid 12.0.0) with nine critical XSS-bypass advisories (GHSA-cmwh-pvxp-8882 and eight more), plus katex prototype-pollution bypass and lodash-es high via chevrotain. The chain that makes this real rather than a badge: repo content -> agent emits a mermaid fence -> the Mermaid card (ui.jsx) renders it via mermaid strict mode -> mermaid sanitizes with dompurify -> innerHTML. The sanitizer was the vulnerable component in that chain. `npm audit fix` cleared mermaid (12.0.0 -> 12.2.0, katex -> 0.18.10) and monaco (0.56.0 -> 0.57.0) but could not fix dompurify under monaco, because monaco-editor pins it exactly ("dompurify": "3.4.15" - verified against the published manifest); no in-range fix exists. Remedy: an npm `overrides` entry in frontend/package.json forcing `dompurify@^3.4.17` for the whole tree (the app has no direct dompurify import - verified by grep - so the override touches only monaco's and mermaid's transitive copies; a patch-level bump within the same minor). Result: `npm audit --omit=dev` reports 0 vulnerabilities; npm ls shows dompurify 3.4.17 deduped under monaco and overridden under mermaid.

Traps hit and handled: npm rewrote package-lock.json CRLF -> LF (the R59 P1 trap); restored byte-level so the diff shows the 258 real lines, not 17k re-ended ones. First smoke run after the rebuild exited 1 and did not reproduce in five subsequent runs (three back-to-back clean) - attributed to first-load-of-new-bundle timing, not a code defect; if it recurs, investigate before waving through. Gates: npm audit 0, vitest 175/175, build clean, eslint 0, dock smoke 20/20 (3 consecutive exit 0).

#252 (HIGH, closes the R66 "pip-audit gap"): `uv run --with pip-audit pip-audit` reported 36 advisories across 8 runtime deps - pyjwt 2.13.0 (14; fix 2.14/2.15), pydantic-ai + pydantic-ai-slim 2.40.0 (11; fix 2.53.0), mcp 2.1.1 (CVE-2026-59951; fix 2.2.0), urllib3 2.7.0 (3; fix 2.8.0), fastmcp 4.0.3 (2; fix 4.1.2), filelock 3.32.6 (3; fix 4.2.1), certifi (fix 2026.10.19), opentelemetry-api 1.44.0 (fix 1.45.1). Fix: direct floors raised in pyproject.toml (fastmcp[server]>=4.1.2, pydantic-ai>=2.53.0) + `uv lock --upgrade` for the transitives. One real regression surfaced and was surgically avoided, not adapted: somewhere in pydantic-ai 2.54-2.61 a tool's `ModelRetry` stopped appearing in message history as `RetryPromptPart` and started appearing as `ToolReturnPart` (probe in .scratch/probe_retry.py; 2.53.0 keeps the old part type, 2.61.0 does not) - the engine's whole tool-error feedback loop (R25; tests/test_edits.py retry-hint assertions) reads RetryPromptPart, and 3 tests failed on 2.61.0. Since 2.53.0 already contains all 11 advisory fixes (max required version across them is 2.53.0), the floor is pinned `>=2.53.0,<2.54` with a comment; the 2.54+ adaptation is logged as its own follow-up ticket rather than smuggled into a security bump. Gates ran against the locked set in a side venv (`$env:UV_PROJECT_ENVIRONMENT=.venv-verify; uv sync --frozen`) because the live server (pid holding websockets/primp .pyd locks) runs from this checkout's .venv and `uv sync` cannot complete there - the plain `.venv` is now partially upgraded and needs one bounce + `uv sync` from the user to finish; server itself untouched per safety rules. Evidence: pip-audit on the frozen lock export -> "No known vulnerabilities found" (0 advisories, was 36); pytest 875 passed / 1 skipped rc=0; ruff clean; mypy clean (72 files).

#249 (MEDIUM): gh_pr_create passed agent-generated title/body through run_captured's shell branch - `' '.join(argv)` + shell=True - so cmd metacharacters in a PR title executed as extra commands (red test proves it: title `T & echo PWNED` made `PWNED` appear in the tool output). Fix is the gh_mirror._gitOrigin precedent: `shutil.which('gh')` resolved at call time, fixed argv list, no shell anywhere in the chain; gh missing from PATH returns a readable install hint instead of a spawn error. gh_pr_view got the same treatment (its only arg was an int, but one resolution mechanism per toolset). This also clears bandit B604 at tools.py's old _run(shell=use_shell) site. Test stubbing moved from cmd's cwd-search (workdir\gh.bat found because cmd tries CWD first) to an explicit PATH prepend in the test - same stub file, same assertions, intent preserved; plus the new injection probe test_gh_pr_create_shell_metacharacters_never_execute. Residual accepted: when gh itself resolves to a .bat/.cmd (test stubs only; the real CLI installs gh.exe), CreateProcess routes through cmd.exe and an embedded double-quote in an argument could theoretically re-enter cmd's parser (BatBadBut-class) - production gh.exe path has no cmd in the chain at all. Not done on purpose: the knip call at tools.py find_unused_exports still uses shell=True with a static npx string (no agent input; separate surface, left for its own ticket if ever needed), and no attempt was made to force .exe stubs in tests. Evidence: red (injection executes) then green on tests/test_git.py 6/6; pytest 876 passed / 1 skipped rc=0; ruff clean; mypy clean.

#250 (LOW): the three token compares in server.py (authorize's Bearer/cookie/query disjunction, /auth/check's cookie check, /login's password check) were plain ==/!= — a timing side channel on a long-lived secret (loopback-only, so LOW, but free to fix). All three first ran through secrets.compare_digest behind an .isascii() guard, because compare_digest raises TypeError on non-ASCII str and every seam must fail closed instead of 500ing (round 1 below moved every seam to `_ct_eq` and retired that guard). Test seam: the timing itself is not honestly measurable, so the regression proof is (a) behavioral — non-ASCII candidates via the reachable seams (query param, login body; header values cannot carry non-ASCII, httpx/h11 reject them client-side) return 401, never 500 — and (b) a source-parse tripwire (R64/R65 precedent) pinning compare_digest in the authorize/auth_check/login slices so a revert to != fails loudly. All 27 pre-existing auth/server tests pass unmodified. Not done on purpose: the accepted trade-off (token in query string for EventSource) stays as-is per R66; no cookie hardening flags added (secure=False is correct for plain-HTTP loopback; httponly+samesite already set). Evidence: tests/test_server.py 29/29; pytest 878 passed / 1 skipped rc=0; ruff clean; mypy clean.

#251 (LOW): mermaid.initialize() in ui.jsx left securityLevel at the library default — v12 happens to default to 'strict', but the render sink is agent-generated fence content reaching innerHTML, so the guarantee is now explicit: `securityLevel: 'strict'` (with a comment naming why). Single initialize site in the tree (Artifacts.jsx renders through this Mermaid component). No jsdom render test for the option itself — the pinned value is a one-line config the source shows; frontend gates carry the change: build rc=0, vitest 175/175, eslint 0.

R66 post-push review round 1 (both axes): converged 🔴 — the first #250 pass covered authorize/auth_check/login but TWO more token compares survived as plain ==/!=: /runs/{id}/events (cookie/bearer/query disjunction, the EventSource seam) and the /runs/{id}/ws handshake. Both verified in source, both fixed. All five seams (nine compares) now route through one `_ct_eq(candidate, expected)` helper — secrets.compare_digest over UTF-8 bytes, which also retires the .isascii() guard dance (bytes compare_digest never raises on non-ASCII; non-ASCII simply mismatches). The tripwire grew slices for run_events/run_ws plus the auth_check negative assert it was missing (review: a padded compare_digest could pass it). Spec-axis 🔴 "#253 doesn't exist" was a greppability gap, not a missing ticket — #253 lives in the planning DB; ROADMAP R66 body now carries the [FIXED] markers, the <2.54 ceiling rationale, and the #253 pointer. Waived with reasons: three gh-resolution mechanisms (git toolset _gh / ci toolset _gh / gh_mirror._gh_path — different error surfaces: install-hint vs stderr-sniff vs None; consolidation is refactoring outside R66), transitive CVE floors living only in uv.lock (inherent to transitives; the lock is the install path), test_server_auth.py importing the server fixture from test_server instead of conftest (moving it means touching mixed-ending test_server.py, which the edit tool normalizes — the exact trap this round repaired), and the suggestion to deliberately normalize test_server.py's endings (needs user consent; contradicts preserve-endings until they say otherwise). Evidence: pytest 878 passed / 1 skipped rc=0; ruff clean; mypy clean.

R66 post-push review round 2 (both axes, range e328a70..d7866ce): Standards 🔴 ROADMAP.md carried the R66 findings block three times (the pushed range added the authoritative copy on top of two stale ones — the oldest still claimed "pip-audit not installed"); deduped to the one authoritative copy (get_planning serves ROADMAP.md verbatim, so a stale duplicate was live). 🔴 RESCUE.md's "Last known-good commit" row still said d6a121f/R65 while R66 had landed through 161ee61 — updated (a successor would have restored to a pre-R66 commit). 🟡 authorize/run_events had the same three-transport token disjunction duplicated verbatim and already diverging in operand order — extracted `_authed(request)` (one constant-time check shared by both; run_events' now-dead `token_q` param dropped, the query transport still works via `request.query_params`). 🟡 the tripwire only asserted membership ("'_ct_eq' in slice"), which passes at 1-of-3 transports — rewritten to pin counts (3 in _authed, 1 per single-compare seam, zero private compares in authorize/run_events) with negatives on both operand orders. Spec ✗ corrected in ROADMAP + above: "SIX seams" enumerated five (five seams, nine compares). Also corrected: "auth tests moved" overstated — only the #250 seam tests moved (four broader auth tests remain in test_server.py); the #250 paragraph's .isascii() sentence is now marked historical. Not fixed (pending user decisions): test_server.py's endings — byte forensics show 479fcc4 and e328a70 were uniformly CRLF and 8e2cbe6 ("restore mixed endings") actually created the current mixed state (516 CRLF / 226 LF-only lines, matching no prior blob); restoring byte-exactness requires bulk EOL edits (prohibited without permission) and full-file normalization needs consent per the standing waiver. Evidence: tests/test_server.py + test_server_auth.py 29/29 rc=0 (side venv, --no-sync).

#254/R67: chat autoscroll pinned the user to the tail of the conversation. Chat.jsx called `bottomRef.scrollIntoView({behavior:'smooth'})` on EVERY `[messages]` change — i.e. on every streaming delta — so while a run was live, reading anywhere but the bottom was impossible: each delta yanked the scroller down again. Confirmed by measurement, not the original "page scrolls" reading: the document never scrolls (dock root is h-screen; scrollHeight === innerHeight and scrollY === 0 in every sample, both bundles) [probe: .scratch/probe_chat_scroll_v2.py — RED on the old bundle: user at scrollTop 0 of a 19k px conversation, deltas dragged it to the bottom (23004) within ~6s, scrollY 0 throughout]. Fix: scroll the chat's own scroller directly (`scrollRef.current.scrollTop = scrollHeight`, never scrollIntoView — it walks all scrollable ancestors by spec) and only while the user is within 24px of the bottom (onScroll arm/disarm); sessionId change re-arms (opening a conversation lands at the latest — hand-verified in the live UI); the user sending their own message re-arms (last message role === 'user'). Green: same probe holds scrollTop 0 through the entire stream incl. the terminal reloadMessages [probe: .scratch/probe_chat_scroll_v2.py — GREEN twice, max_scrollTop 0, page scrollY 0]. Known benign race: a delta landing between a programmatic scroll and its event dispatch wins that one frame; a real wheel gesture spans frames and disarms as expected (observed live). Also shipped the request that started R65: the Prompt textarea is now `resize-y` (min 3.25rem, max 16rem) so a long prompt can be grown to read in full. Adjacent finding logged, not fixed here: `streaming` state leaks across session switches (a live run in session A disables the prompt and shows Stop in fresh session B until A's SSE closes). Evidence: probe RED(old)/GREEN(new) x2; vitest 175/175; eslint 0; build rc=0.

#255/R67: the Explorer tree walk entered .venv-verify. GET /sessions/{id}/tree took ~38s and returned 2.08 MB on G:\pydantic [probe: in-page fetch timing 37.7s via the live UI; direct walk timing after the fix 0.09s / 0.14 MB] because the walker's skip set knew `.venv` but not `.venv-verify`, the side venv R66 created because the live server locks .venv — a full site-packages tree walked on every Explorer refresh, and ui_smoke's 15s tree wait failed. Fix: all three workdir walkers (tree, files, renders) skip any entry whose name starts with `.venv`, so future side venvs are covered by construction. Test seam: tests/test_server_tree.py (new sibling file — test_server.py is the mixed-EOL file the edit tool normalizes; new tests go to siblings per the R66 waiver), one test per walker, red 3/3 on the old code via stash, green 3/3 after. Evidence: pytest 881 passed / 1 skipped rc=0 (side venv, --no-sync); ruff clean; mypy clean (72 files); ui_smoke chat_resize true after the bounce.

#R68: the Planning dock panel fetched planning data exactly once per workdir change, so tickets/roadmap items the agent created mid-run never appeared in the visible tickets list until the project was re-selected - while the GitHub mirror of the same write WAS visible (gh subprocess + issue on github.com), which read as "logged on GitHub, not locally". The local write was always real (create_ticket tool result names the local id; the DB row lands in the same call); only the visible list was frozen. User rule: local planning writes must ALWAYS reflect in the visible tickets.

Fix: Planning joined the R59 P2 visibility-gated store as a workdir-keyed `planning` topic (sessionTopics.ts fetcher -> api.getPlanning; Planning.jsx reads useSessionData and calls store.refresh() after its own mutations; Workspace.jsx's visible() gate gained an optional key picker - default sessionId, planning counts under workdir - so it polls only while visible, refetching every 2s tick).

Real bug found under it: sessionData's composite key was `sid + ':' + topic` and the tick re-split on ':'. A Windows workdir key (`G:\pydantic:planning`) split at the drive-letter colon -> topic lookup failed -> the key fetched once on subscribe and then never again - exactly the original symptom, now deterministic. Key separator is '|' (KEY_SEP) with a regression test (colon-carrying scope id polls on each tick). Probe: .scratch/probe_planning_live.py - agent-equivalent POST /planning/tickets appeared in the visible panel in 3.9s, DELETE cleared it in 2.6s, no user action, 3 polls/7s while visible. Gates: vitest 179/179 (3 new sessionTopics tests + 1 store regression), eslint 0, build clean; ui_smoke exit 0 on rerun (first run's monaco "never mounted" did not reproduce - same flake class R66 recorded: first-load-of-new-bundle timing).

Known gap, not fixed here: the smoke walk's Diff sub-panel showed a transient "loading..." mid-walk (mid-walk screenshot timing, gate verdict does not cover stuck-loading); and local statuses #254/#255 still read todo though their fixes shipped in 42587fb/2a3dc13 - the previous session never called update_ticket, so their GH mirrors (#104/#105) also stay open. Pending user decision.

#260/R67: the phantom window scrollbar. The document scrolled to ~1704px on a 911px viewport with nothing painted below the fold (user: WINDOW SCROLLS true, offenders []). Diagnosis through the user's console (their tab carried a saved-layout state a fresh browser could not synthesize): rect walk and margin walk both empty; hide-one-child binary search isolated the dockview split-view subtree; arithmetic (28 + 853 + 819) pointed at stale restored geometry. Reproduced red via a poisoned cd-layout-v1 [probe: .scratch/probe_dock_phantom.py - V3 floating group at top:1200 -> docScroll 1082 > 911, offenders []] - dockview re-fits grid node sizes on restore (V1 inflate x1.9 and V2 vertical 853+819 both stay green) but restores floatingGroups[].position VERBATIM, so a floating panel saved from a taller window leaks its off-container box into documentElement scrollable overflow while painting nothing visible.

Fix, two layers: (1) root cause - clampFloatingGroups(layout, bounds) in layoutStore clamps each floating anchor (any AnchoredBox corner: top/left/right/bottom, floored at 0) to keep >=120px on screen (FLOATING_MIN_VISIBLE - title bar ~35px, keeps the panel grabbable), wired through loadSavedLayout(storage, isKnown, bounds) from Workspace with window.innerWidth/innerHeight; (2) belt - overflow-hidden on the dock wrapper div (min-h-0 flex-1) so no dockview geometry can ever scroll the window again. User's existing poisoned blob self-heals: the clamp runs on every restore and the next debounced save persists the clamped position. Residual, documented: a clamped panel can still overhang the fold (200px panel at top 781 bottom 981) - clipped by the belt, drag to fully fit; full-fit clamping needs size-aware math, declined. Tests: 5 new vitest cases in layoutStore.test.ts (all four corner forms + floor 0, in-bounds untouched, no-op on junk/popouts, bounds back-compat, loadSavedLayout integration). Evidence: probe_dock_phantom red->green (V3 911==911 post-fix), floating window restored on screen at inset 753px/title bar visible, probe_window_overflow full matrix 10 states green, vitest 184/184, eslint 0, build clean.

Post-push review (5944893): the four-corner clamp shape was verified against the vendored dockview-core typings (AnchoredBox = Size & (TopLeft|TopRight|BottomLeft|BottomRight)) - not speculative. One real gap caught: the user-preset apply path (applyPresetByName -> fromJSON) bypassed the clamp - a preset saved on a taller window would restore its floating panel off-screen (belt stops the scroll, not the invisibility). Both restore entry points now share one floatingBounds() policy (window bounds, deliberately: floats overlay the footer, and innerHeight-120 always clears the dock bottom). FLOATING_MIN_VISIBLE exported so tests derive 791/1320 instead of restating the arithmetic; the per-corner max map deduped to one cap per axis. Declined: dock-box bounds (looser cap is safe by the 120>58 margin), size-aware full-fit clamping (same residual as above). Gates after: vitest 184/184, eslint 0, build clean, both probes green (probe_dock_phantom: no variant reproduces the scrollbar; probe_floating_visible: PASS).

#261/R69: agent-driven editor reveal - "show me where X is done" loads the file into the editor, scrolled to and highlighting the cited lines; path:line citations in chat became clickable links that reveal the same way. Two entry points, one path: both produce a `cd-open-file` window CustomEvent ({path, start, end}); Workspace owns the single listener (showPanel('editor') then fileWs.openFile(path, reveal) - refs keep it mount-once while always calling the latest openFile, which closes over live tab state). Entry point B: the new reveal_code tool (src/codingdude/reveal.py, registered in plugins build_all) is pure UI signalling - validation only (containment via resolve_workdir_path, is_file check, line clamps/swaps, ModelRetry on bad paths so a dead click cannot reach the UI). Zero engine plumbing: TOOL_CALL_START already carries tool_name + args (as a JSON string) to the browser; App.jsx parses them with parseRevealArgs and dispatches the event. Entry point A: rehypeCitations (frontend/src/citations.ts) is a hand-rolled rehype plugin that walks the hast tree - NOT the markdown source, so fenced code, inline code and existing links stay untouched (source preprocessing would corrupt code spans) - and wraps path:line(-end) citations as cdopen:// anchors; Chat's ReactMarkdown a-override renders those as reveal buttons (real URLs unaffected). Reveal mechanics in CodeEditor: selection + revealLineInCenter + a whole-line .cd-reveal-line decoration (index.css, both themes); refs + a pendingReveal ref cover monaco's async mount, and child-before-parent effect ordering guarantees the model holds the new content when the reveal runs. No focus steal.

Bugs the tests caught before shipping: the range swap in reveal.py was a clamp (max) until test_reveal's reversed-range case failed [probe: uv run --no-sync pytest tests/test_reveal.py - 6/6 after fix]; `new URL` on an opaque custom scheme eats the path into the hostname (cdopen://src/app.py -> host 'src', empty pathname), so parseCitationHref is a hand-rolled split - percent-encoding the path in citationHref plus the split survives round-trip tests; edit_symbol duplicated the export prefix on two files and only eslint's parse error exposed it. Evidence: vitest 193/193 (9 new citations tests), pytest 887 passed/1 skipped (6 new test_reveal) + 47 claim_check after doc line-counts updated (App.jsx 674 -> 681 measured), ruff/mypy clean, build clean; live probe .scratch/probe_reveal.py PASS against the rebuilt dist (cd-open-file -> editor panel -> pyproject.toml tab -> monaco mounted -> 5 .cd-reveal-line elements for lines 2-5). Known limits, deliberate: replayed history does not auto-reveal (loadMessages keeps no tool args - A's clickable links cover history); sub-agent reveal_code calls work only if their toolset includes it; the reveal decoration persists until the next reveal (selection moving does not clear it).

Post-push review (32a1415..4ac69e3, both axes): five verified fixes in the follow-up commit — (1) the cd-open-file dispatch sat inside the setMessages updater (updaters must be pure; StrictMode double-invokes them in dev, double-dispatching openFile): hoisted before the updater; (2) applyReveal called createDecorationsCollection per reveal and dropped the old reference, so highlights stacked forever: one collection ref, .set() replaces; (3) range normalization diverged — the tool path swaps a reversed 9-3 while a clicked 9-3 citation collapsed to one line (applyReveal clamped): one shared normalizeRange now backs parseRevealArgs, parseCitationHref and applyReveal; (4) the reveal nonce was Date.now(), colliding when two parallel reveal_code calls land in the same millisecond (second reveal silently skipped): monotonic counter; (5) the .cd-reveal-line comment carried a bare 0x97 (Windows-1252 em-dash — invalid UTF-8 the decoder renders as U+FFFD) plus a stray CRLF: byte-repaired per the R59 P4 zero-mojibake rule. Also: R69's ROADMAP body was empty (R66-R68 all carry one) — written; the reveal.py docstring claimed validation stops a bogus path from reaching the UI, which is false (the UI fires on TOOL_CALL_START, before the tool runs) — doc amended to what validation actually buys (the agent self-corrects via ModelRetry); gating the reveal on TOOL_CALL_END was considered and declined because FunctionToolResultEvent fires for RetryPromptPart too, so END-gating needs result-string sniffing. Withdrawn after byte-level verification: the 'phantom -/+ repo_map line' and the code-design.md/index.css/plugins 'trailing whitespace' flags — no byte defects; the -/+ was PowerShell console mangling of \r in diff output and --check was flagging the \r of added lines in consistently-CRLF (or single-CRLF) files. Evidence: vitest 195/195 (2 new: clicked-reversed-range swap + normalizeRange units), eslint 0, build exit 0, pytest test_reveal 6/6, ruff + mypy clean.

#263/R71: executed kickoff prompts - a session's first turn rides an orientation block the agent acts on, instead of the pipeline living only in passive instructions (the diagnosed reason deployed agents skipped plan/ticket/gates). kickoff.py: kickoff_mode(workdir) classifies 'new' vs 'existing' via a bounded top-two-level scan (project markers + source suffixes; codingdude scaffold output - ROADMAP/CONTEXT/HANDOFF/reference/.codingdude.toml - is deliberately not a marker, because ensure_project_scaffold runs before the kickoff is computed); kickoff_block resolves text as .codingdude.toml [kickoff] override > bundled versioned prompt (prompts/kickoff-existing.md = takeover orientation + contract re-anchor; kickoff-new.md = ask_user interview before scaffolding); best-effort - failures warn and return ('','') so orientation never blocks a run (scaffold contract). Engine seam: _assemble_agent composes kickoff + separator + user prompt BEFORE build_run_prompt only when prepared.history is empty (first turn of the session; NOT the created_session flag - the UI pre-creates sessions so that flag is always False for web runs), and traces {'type':'KICKOFF','mode':...}; USER_PROMPT still carries the original text so the live chat bubble shows the user's words. History stays faithful (compaction/replay see what the model saw). Downstream catch: on refresh App.jsx rebuilds user turns from stored user-prompt parts verbatim, so the kickoff would leak into the first bubble - GET /sessions/{id}/messages therefore strips the prefix via split_kickoff (strips only a real '## Kickoff (' header followed by the separator; a user message containing bare '---' passes through). Config: load_project_config surfaces [kickoff], dropping non-text values with a warning (falls back to bundled).

Evidence: red-green TDD - tests/test_kickoff.py 16/16 (mode selection incl. scaffold-only-still-greenfield, override precedence, non-string fallback, compose/split round-trip, engine first-turn ride + KICKOFF trace event, second-turn clean); server end-to-end test_run_streams_ag_ui_events extended - worker echo run on a fresh workdir fires the greenfield kickoff and the /messages route returns the bare user text (18 passed with session tests). Gates: full pytest, ruff, mypy run before commit.

#264/R72: worker-death forensics + extraction endpoint parity - two live incidents, two seams. (1) Worker stderr capture: start_run spawned the worker with no stderr redirection, so a pre-boot death (uv trampoline failure, ImportError - live symptom: exit 1, zero worker-log lines, generic RUN_ERROR "worker exited unexpectedly (code 1)") left zero evidence; stderr now lands in logs/worker-{run_id}.stderr.log (parent closes the handle after spawn; the child keeps its inherited copy - no deadlock risk, unlike PIPE), and _reap_worker reads the tail (last 2 KB via _read_stderr_tail, read at reap time by path), logs WORKER_STDERR at WARNING, and folds the run id + a collapsed tail (last 400 chars) into the RUN_ERROR message so the UI names the cause; stderr logs older than 7 days are pruned in create_app alongside the stale-prompts sweep (same policy, symmetric). (2) Extraction endpoint parity: worker.run() resolved the extraction slot WITHOUT config.models.fallback_base_url while the main/vision slots and engine._build_subagent_model all pass it, so a coding-plan-only key made every run-end memory extraction POST to the standard Z.ai endpoint and 400; the config-driven slots (extraction, vision) now resolve through one helper - worker._resolve_worker_slots - that passes fallback_base_url for both, the same #212 seam as the engine, so worker and engine cannot drift again; failure semantics unchanged (an unresolvable slot disables extraction and warns, never fails the run).

Evidence: red-green TDD - tests/test_run_janitor.py 10/10 (RUN_ERROR carries run id + stderr tail; graceful when the file is absent); tests/test_worker.py +2 (both slots route via fallback_base_url through the #212 seam; tolerance contract); the spawn-wiring test in tests/test_server.py was proven red by stashing server.py (stderr file absent -> FAIL) then green after restore. Full gates: pytest 916 passed/1 skipped, ruff clean, mypy clean (74 files).

#266/R72: post-push review of 284819e (both review axes converged on the same defect) - review() endpoint parity: the #265 fix routed run()'s config-driven slots through _resolve_worker_slots, but worker.review() kept a per-call-site extraction resolution _resolve_model(config.models.subagent, providers=...) WITHOUT fallback_base_url - the exact drift R72 claimed closed - so --review mode (POST /sessions/{id}/review) resolved the extraction slot against the standard Z.ai endpoint with a coding-plan-only key, and because review_diff_findings swallows failures the review button returned a silent "CLEAN - no findings" instead of erroring; review() now passes fallback_base_url (same three-arg shape as run()), and the swallow became a logged warning (no silent catch; Engine still falls back to its own resolution). Second finding was a proof gap, not a defect: the 7-day stderr-prune sweep in create_app had no test - one aged-file test now pins it (8-day-old capture removed, fresh one survives the same boot). The worker.py edit briefly landed mangled (edit_symbol stripped the async def header and stranded the body at module level) - 33 subprocess-dependent test_server failures caught it immediately; repaired before any commit. Evidence: red->green (routing test failed with (name, None, providers) exactly reproducing the drift, green after the one-line fix), tests/test_worker.py 21/21 + tests/test_server.py full suite green, full pytest 918 passed/1 skipped, ruff clean, mypy clean (74 files).

#267/R73: GitHub contribution strategy — three user decisions recorded (private now / public later; PRs for everyone including maintainers and the agent, protected main; formal semver releases). docs/GITHUB-STRATEGY.md is the ops source of truth: branch model (squash-merge only, humans feat/fix/docs branches, agents codingdude/* worktree branches), consent vocabulary remap ("push" = branch + PR, "merge" = squash-merge; the post-push review becomes pre-merge code-review), CI policy (required test + frontend, advisory bench), the two-population issue bridge (local planning store stays the source of truth, gh_mirror stays one-way; promoting an external issue creates a local ticket whose auto-mirror issue is closed as duplicate — manual step by design, reusing the docs/agents/triage-labels.md five-role vocabulary instead of inventing labels), release runbook (dual version pins: pyproject.toml AND frontend/package.json move together; CHANGELOG ## Unreleased per merge; tag only on main), security intake, go-public checklist, and the activation sequence. ADR 0005 records the decision and the rejected trunk-based alternative. CONTRIBUTING.md rewritten (PR flow, evidence-in-body rule, frontend gate expanded to lint+vitest+build, review SLA, merge behavior, Discord/security routing). .github/: PR template (Summary/Tracking/Evidence/Risk+CLA), bug + feature issue templates matching COMMUNITY.md field conventions, config.yml routing security to SECURITY.md and support to Discord. ci.yml: bench split into its own advisory job (benchmark noise must never block a merge) and a new required frontend job (npm ci, eslint, vitest, build; node 22, npm cache keyed on frontend/package-lock.json) — closing the gap where a PR that broke frontend/ passed CI. AGENTS.md issue-tracker section corrected to state the planning store is primary and the .scratch markdown layout is wayfinder-only (the stale text had already caused a reviewer misread in R67). GitHub labels: needs-triage, needs-info, ready-for-agent, ready-for-human created; wontfix and done already existed. Deliberate sequencing: branch protection on main (required checks test + frontend) can only be enabled AFTER the first PR names those checks, so the agent's direct-push convention ends at that activation step, not at this commit.

Evidence: yaml.safe_load('.github/workflows/ci.yml') parses 3 jobs (test 5 steps, frontend 6, bench 3); gh label list shows the full five-role set + done; change is docs/templates/CI-only — no python or frontend source touched.


CI bring-up (first PR run, #124) caught four real defects in one cycle - the required gate earning its keep on day one. (1) bench.py carried trailing whitespace in its license header: pre-existing debt outside the local 'ruff check src tests' habit, exposed because CI lints 'src tests bench.py'; fixed, and the local gate command now matches CI. (2) GET /checklists + /checklists/{name} resolved repo-root reference/checklists - a runtime-seeded, UNTRACKED directory (git ls-files reference = 0 files) that only exists where scaffold had run; a fresh checkout got an empty list and test_checklists_endpoints died on StopIteration. The test had been passing on leaked environment state. Both endpoints now serve the bundled package data via scaffold._bundled_checklists() (importlib.resources, the same source scaffold seeds from) - one source of truth; module-level import makes the loader a patchable seam, and a regression test monkeypatches it to prove the endpoints read bundled data (unknown names 404 from the same loader, so a bundled-only install can never be probed into arbitrary file reads). (3) actions/checkout defaults to depth 1, which made claim_check's historical commit refs ('commit does not exist: 96fbb6e' across RESCUE/ROADMAP/code-design sweeps) unresolvable; fetch-depth: 0 on the test job. (4) The deep one: check_paths exemptions were machine-dependent through git check-ignore. Three layers, each proven by probe before fixing: ambient machine git config is now pinned (GIT_CONFIG_GLOBAL to the null device, GIT_CONFIG_NOSYSTEM=1, -c core.excludesFile=nul - local probe: a global excludesFile holding '*' exempted store.py and no-such-dir/ exactly as CI showed); _is_ignored no longer fabricates a directory claim for FILE tokens (it probed token+'/' for every token, and git 2.56 on the runner phantom-matches nonexistent trailing-slash paths where local 2.55 does not - the runner-side debug steps printing cc._path_exists/_is_ignored internals and per-variant check-ignore rc were the only witnesses, since 2.55 could not reproduce); and DIRECTORY claims are now probed as a file inside the tree (frontend/dist/x) - directory-only ignore patterns match their contents, same answer, no trailing-slash path involved (no-such-dir/ still phantom-matched after the file-token fix). Regression tests inject a hostile global config + XDG home and assert the repo's own rules still bite (.scratch/ stays exempt, store.py stays a finding). Not chased: test_run_janitor's proactor 'Event loop is closed' teardown noise failed once (run 2) and passed every other run - Windows asyncio GC noise, ticketed only if it blocks a merge. Evidence: final run 40564877742 all three jobs green (test 9m52s, frontend 2m10s incl. vitest, bench 36s); local: pytest tests/test_claim_check.py 55 passed (2 new regression tests), ruff clean on 'src tests bench.py tools/claim_check.py', mypy clean (74 files).

#281/R75: codegraph boot/refresh ran `codegraph init` on an existing index — which no-ops forever. Symptom: every session start printed "Already initialized in <dir> — Use codegraph index/sync", and the #203 stale self-heal reported "index was stale; re-initialized" while changing nothing, so staleness re-fired every boot (an infinite banner loop) and the R14 mid-run refresh emitted INDEX_REFRESHING ok=True while the graph stayed old. Probe (.scratch/probe_codegraph_sync.py) established the CLI contract: init on an existing index = 0.15s no-op, banner, index mtimes unchanged; sync = 0.61s after an edit (index updated), 0.30s clean; index = true full rebuild. Fix in codegraph_boot.py: `_run_codegraph_init` became `_run_codegraph(subcommand, ...)` (one runner, parameterized reasons) plus `_update_index` = sync first, falling back to a full `index` rebuild on failure (init is useless on an existing index, so the fallback must be the rebuild). boot_codegraph: missing index → init, stale → _update_index (reason 'index was stale; synced' / '; rebuilt'); refresh_codegraph_index: existing → _update_index, missing → init; ensure_codegraph_index unchanged. Tests: 8 new red→green in tests/test_codegraph_sync.py (sibling file — test_codegraph_boot.py is mixed-EOL, R49 lesson), covering stale→sync-only (init never invoked), sync-fail→rebuild, both-fail→failed, and refresh's two branches. Evidence: pytest 928 passed / 1 skipped (920 + 8 new), ruff clean, mypy clean (74 files); target-suite 36 passed. Tooling: the edit_symbol header-strip mangle (R72/#266 precedent) recurred — def lines stripped, bodies stranded at module level, caught by ast.parse/import before any test run and repaired by rewriting the damaged tail with one edit_file; edit_symbol on this repo's Python should be treated as suspect.

#284/R76: per-run startup tax — repo_map walk + MCP pre-flight. Two findings from profiling the run path; one of them dissolved under probe. (1) build_repo_map did `sorted(root.rglob('*'))` — enumerating .venv/node_modules before per-file SKIP_DIRS filtering — measured 4.2-4.5s on this repo; plus, once the budget filled, the file loop kept parsing signatures for every later file even though `add` could accept nothing. Fix: top-down os.walk with in-place `dirnames[:]` pruning (sorted dirnames+filenames keep output deterministic) + early `break` once `size >= budget` (output-identical: adds can only fail after that point). Benchmark (.scratch/bench_repo_map.py): old 4.24/4.34/4.50s vs new 0.94/0.96/1.22s on this repo — ~4x, ~3.3s saved per run; compare_benchmark timed out because the tool's 120s cap cannot repeat a 4.3s function, so direct timings are the cited evidence. Walk order is now DFS (root files, then each dir), so the budget tail may include different files than before — same contract, same shape, count line identical. (2) The claimed "MCP double-spawn" was WRONG: probe (.scratch/probe_mcp_spawn.py + probe_mcp_engine.py, marker-spawn fixture tests/mcp_marker_server.py writing pid lines per process start) showed ONE process spawn across verify + agent run — fastmcp 4.1.4's StdioTransport keeps the child alive across session close, and the next enter reconnects and re-handshakes on the same process. The real tax: pre-flight verified 4 servers SERIALLY (red test: 13.4s for 4 sleeping servers) and the run paid a second initialize handshake + re-list per server. Fix: verify_mcp_toolsets verifies concurrently (asyncio.gather, order-stable report) and keep-enters healthy sessions (pydantic-ai MCPToolset enter is refcounted, _running_count) — the agent's enter reuses the live session, and verify's list_tools cache serves the run's tool listing; a failed list unwinds its own session before retrying (no refcount leak). The held session closes at worker exit (stdio EOF ends the child). Defaults now pin @z_ai/mcp-server@0.1.6 and chrome-devtools-mcp@1.12.0 instead of @latest (registry round-trip per spawn + silent upgrades). Tests: tests/test_repo_map.py +1 guard (skip-dirs contribute zero entries), tests/test_mcp.py +3 (spawn-reuse through engine.run, pre-flight concurrency bound 4.5s, fail-first retry recovery with is_running True after verify) + @latest assertion updated. Evidence: full suite 932 passed / 1 skipped, ruff clean, mypy clean (74 files); targeted suites green before/after each red.

#284-287/R77: run-failure visibility — the synthesized error popup's chain, verified against this checkout then fixed end to end. Root cause: arch_lint (async tool) ran the sync ArchLint.report inline on the worker's event loop — measured 4.3s on src/codingdude (6m31s on the external workdir that produced the popup), past uvicorn's 20s ws ping timeout, killing the socket mid-run; the reaper then fabricated a RUN_ERROR padded with MCP stderr chatter. (1) #284: arch_lint awaits asyncio.to_thread(lint.report, workdir); report() feeds active/waived/stale-waiver sections from ONE check() (was 4 scans: check twice + _stale_waivers twice, each stale pass re-running check — _stale_waivers deleted, report was its only caller); _trees passes bytes to parse_python (ast.parse applies the PEP 263 declaration itself; ValueError — UnicodeDecodeError's parent — covers undecodable sources, skipped like SyntaxError) because read_text(utf-8) crashed whole scans on UTF-16/binary .py files. (2) #285: _sender_loop returns delivery truth (False after WORKER_WS_LOST) and run() logs WORKER_TERMINAL_DROPPED + exits 1 when the terminal never reached the server — the reaper's message and the runs row's exit_code tell the truth; engine-side persistence is unchanged (the durable end-state is written in _finish_run before delivery matters). (3) #286: /trace reads a growing tail window (64KB, x4 until `limit` complete lines or file start, partial first line dropped, limit clamped 1..1000) instead of read_text().splitlines() on the whole file — GET /trace?limit=50 on a generated 78MB trace measured 0.180s -> 0.014s best-of-3 (probe .scratch/trace_bench.py run on each side of the diff); the replay contract was pinned first: a 200KB trace (bigger than one window) returns exactly events 1950..1999 for limit=50. (4) #287: _stderr_hint filters known-benign MCP chatter (time=/level= lines, temp-dir notice, 'unknown arguments', server banners) out of the reaper's hint; WORKER_STDERR warning keeps the full tail (#264 forensics contract); an all-noise tail yields an empty hint so the message carries no invented cause. Tests: tests/test_archlint.py +3 (counting subclass pins check()==1, non-UTF-8 tolerated, loop services ticks during the scan), tests/test_worker.py +4 (sender True/False; run() exits 0/1 via boundary mocks — config/db/Engine/websockets only, matching the review() test style), tests/test_server.py +4 (trace contract x2, hint filter x2). Evidence: full suite 942 passed / 1 skipped, ruff clean, mypy clean (74 files); claim_check rc=0 on all four commit messages. Tooling: edit_symbol struck twice more (parse_python body dropped by a docstring-only new_body; run() replaced by a mid-section fragment that left a stray module-level await) — both repaired and both caught by py_compile before tests; the R72 warning stands, now twice-confirmed: verify compile after any edit_symbol on this repo.

#282-287/R77 (review pass): post-push two-axis review of origin/main...HEAD (PR #142) found 3+5 yellow findings and 9 nits across Standards/Spec, zero blockers; the Spec axis verified the trace-tail window math is identical to full-scan replay in every boundary case (window-edge newline, file-start growth, limit clamp). Accepted and fixed: (a) skip-dir rule unified — new tools.skip_dir() (SKIP_DIRS + any .venv-prefixed sibling + plain venv) now drives build_repo_map's descent filter and archlint._trees, closing the R75/#255 side-venv class the reviews flagged (a .venv-verify sibling would be enumerated by the walk — dot-dir sorts before src/, eating the budget — and parsed by the linter, yielding site-packages duplicate-body false positives); SKIP_DIRS itself is untouched, so the nine other exact-match consumers keep their semantics, and impact.py's `from .repo_map import SKIP_DIRS` re-export import now points at tools (caught by full-suite collection, proving targeted suites weren't enough). (b) ROADMAP R76 body rewritten — it claimed a nonexistent "mtime signature cache" and stale "pin @latest" wording, the R60 claim-gate class. (c) mcp_config's two zip() calls strict=True. (d) marker-server FAIL_FIRST read context-managed. (e) concurrent-preflight timing bound 4.5s -> 7.0s (CI-variance flake risk per the #250 precedent; the serial floor is 8s+ so the bound still discriminates). Waived, reasons recorded: keep-entered MCP sessions are never released per-run by in-process drivers (evals/bench loop spawns fresh per scenario — bounded; worker processes are per-run so the hold closes at exit by design); _stderr_hint's 'mcp server' substring can drop a genuine cause mentioning MCP servers (full tail survives in WORKER_STDERR, documented tradeoff); report()'s second _waivers read stays (cheap markdown scan, off-loop now; changing check()'s contract for it adds API surface); the early budget break fires only on line-budget fills (output-identical, zero reads). Tests +2: test_map_counts_exclude_skip_dirs extended with .venv-verify/plain-venv cases; new test_check_skips_venv_siblings pins that sibling site-packages copies never reach the duplicate-bodies rule. Evidence: full suite 943 passed / 1 skipped, ruff clean, mypy clean (74 files).
#253/R66: the pydantic-ai unpin. The <2.54 ceiling (733aa10) existed to keep RetryPromptPart tool-retry semantics; upstream retired that class by splitting it into the two parts it conflated - a tool ModelRetry now reaches the model as that call's own ToolReturnPart with outcome='retried', and a retry answering no call is the new RetryFeedbackPart (verified in installed 2.66.0 source, not release notes: v2.54.0's changelog does not mention the change - it landed later). Stored histories need no migration: a serialized 'retry-prompt' part still validates and loads as whichever part it always meant. Pin moved to >=2.66.0,<3. No src changes were required - the engine never constructs or inspects retry parts (tool_errors.py raises ModelRetry; upstream owns the representation) - so the adaptation is entirely at the observation seams: a new FunctionModel seam test in tests/test_tool_errors.py asserts a wrapped tool failure arrives as ToolReturnPart(outcome='retried') with the wrapper's message (red on 2.53.0 - the scripted model loops to budget death - green on 2.66.0), and tests/test_db.py pins the storage contract with an exact 2.53.0 dump_json literal (loads as tool-call-id-matched retried return, content verbatim). Seven test files migrated off the deprecated part: scripted-model helpers detect retry feedback via outcome=='retried' instead of isinstance(RetryPromptPart) - test_edits.py's three retry-scenario tests were genuinely red under 2.66 before the migration (the scripted models could no longer see edit-failure feedback), which is the discriminating evidence the seam mattered. Recon before the bump ruled the rest of the surface safe against 2.66: load_mcp_toolsets survives with the same mcpServers shape, the private _run_context/toolsets.abstract imports and all six control-flow exception names survive, ModelSettings.thinking is a superset of our levels, MCPServerStdio's removal touches nothing (we only call load_mcp_toolsets). Method note: the bump was tested in a side venv (UV_PROJECT_ENVIRONMENT=.venv-verify uv sync, then uv run --no-sync), never touching the live server's .venv - the R53 locked-pyd pattern. Evidence: 946 passed / 1 skipped (was 944 + 2 new), ruff clean, mypy clean (74 files). Out of scope, pre-existing: FastAPI on_event DeprecationWarning at server.py:403 fires identically on 2.53 (-W error::DeprecationWarning errors both venvs); ticketed separately if the lifespan migration is wanted.

## R78 run-path speed II: walker scope, trace append I/O, edit-event payload (#288-#290)

Measured pass over the per-prompt hot path (probe .scratch/probe_turn_costs.py), three mechanical fixes, no semantics changes. (1) #288: the harness-owned .scratch/ directory entered the shared SKIP_DIRS walker rule - 1168 of 1519 walked source files were scratch scripts, and dot-dirs sort before src/, so tree-sitter parsed ~1000 .mjs probes before the real code; build_repo_map measured 3.670s per prompt and burned the 6000-char budget on scratch signatures. After: 0.056s (65x), map covers the real 351 files. All 15 walker call sites inherit the rule (repo_map, archlint _trees, structure, delegation, callgraph, refactor _iter_source); only restart.py writes .scratch, no walker needs it; pinned by test_map_excludes_scratch. (2) #289: append_trace_line reopened the trace fd per line - measured 316us/event, once per streamed token (851k delta events in the biggest session = ~107s cumulative loop-blocking); now one persistent O_APPEND fd per trace file (OrderedDict LRU, cap 128, evict-close, OSError invalidates and reopens once). compare_benchmark head-to-head: 126.3us -> 17.8us best (7x). Single os.write per line unchanged, so the #79 atomicity contract stands; contract test test_append_recovers_from_stale_cached_fd pins stale-fd recovery. Windows note: an unlink-while-cached test was rejected because Windows cannot delete an open file and no product path deletes traces (grep-verified) - the honest contract is stale-fd recovery, not unlink resilience. (3) #290: emit_edit shipped full before/after file contents per edit; capped head(2000)+tail(1000) with an explicit marker and *_len fields only when truncated (shell-output precedent) - small files byte-identical, frontend reads only path (App.jsx:448, waterfall.ts, tour.ts verified), full content stays in git. Honest correction to the findings report: the original 160.5MB EDIT_APPLIED figure was a substring misattribution in the trace byte-scan (TOOL_CALL_ARGS deltas carrying edited-file content match the literal event name); true edit-event payload is 9.1MB -> 4.0MB (2.3x, probe .scratch/probe_edit_cap.py) - the real big block, ~211MB of streamed model-typed deltas, is the forensic record and out of scope. Killed by measurement: worker import 0.18s warm, history encode/decode 0.05s, walk itself 0.03s. Evidence: 949 passed / 1 skipped (+3 tests), ruff clean, mypy clean (74 files).

## R79 trace delta coalescing — bounded-loss compact mode behind a toggle (#291)

Design decided with the user before coding: the ~211MB/run streamed-delta bulk (481k TOOL_CALL_ARGS + 366k TEXT_MESSAGE_CONTENT lines in the biggest session) is no longer a latency lever after R78 (17.8us per append), but its disk + line-count cost was addressable without breaking the replay contract. Two user answers fixed the shape: (a) the trace must keep reconstructing in-flight model text after a crash (before any tool turn persists history), so deltas are COALESCED, never removed; (b) the mode is a toggle, `[trace] deltas = compact|full` in config.toml, default compact. DeltaCoalescer (traces.py) buffers adjacent same-type delta events and writes one line per flush window - triggers: any non-delta event passes through after flushing (order preserved, so START/END pairing in tour/waterfall still reads correctly), the current line would exceed flush_bytes (4096), or its age passes flush_ms (250ms, checked at append time when the NEXT delta arrives - no timer task, so a quiet buffer costs nothing and crash loss is bounded to one window). The coalesced line keeps the first event's keys (run_id provenance intact) plus a 'coalesced' count; concatenating deltas reconstructs text exactly, at chunk-level granularity. The split-sink decision is the load-bearing one: engine._make_tracer routes the TRACE path through the coalescer (compact) or append_trace_line (full, byte-identical to pre-R79 traces) while the UI emit path always receives the raw per-token event - SSE smoothness is independent of trace mode, and the two test_server.py SSE delta assertions never exercise the trace path. TraceConfig joins Config following the DelegationConfig pattern; an unknown deltas value fails fast at the load_config boundary. New tests live in tests/test_config_trace.py, leaving test_config.py untouched (R66 lesson: check a file's line endings before editing it). Impact audit: evals replay reads trace for USER_PROMPT-first and TOOL_CALL_START presence only (deltas unused), trace tail endpoint ships lines verbatim (coalesced lines are bounded by flush_bytes + one chunk), frontend reconstructs chat text on reload from DB messages not the trace - confirmed no consumer needs token-level trace deltas.

#292/R80: container preview port publishes loopback-only — decision #98 hardening shipped early as a standalone fix (R80 DE-3 v1 scope). sandbox_create's docker run passed `-p {port}:8000`, which binds 0.0.0.0 on the host: every container sandbox's :8000 was LAN-reachable inbound (finding surfaced in the Q3 audit of tech design #2); the publish spec is now `127.0.0.1:{port}:8000`. The pinning test (test_container_run_publishes_loopback_only) captures the docker run argv at the run_captured boundary — docker_cli is monkeypatched to a harmless real binary so the design-ignored `rm -f` stale-container probe just exits nonzero, and no real docker is needed — and pins both decision #98 container contracts: loopback-only publish, and no `-e` env flags in the creation argv (the no-secrets contract: nothing from the host environment reaches the container). Evidence: red first (assert '55301:8000' == '127.0.0.1:55301:8000' failed on the old spec), then 960 passed / ruff clean / mypy clean (74 files).

#293/R80: evidence gate — drift moved from audit-time to write-time and release-time inside ExecutionStore (DE-1, decision #95 structured-required). set_step gains keyword-only typed evidence fields (command, exit_code, key_output_line) validated by _validated_evidence: all three required for status='done', EvidenceError names the step and states what counts (bool exit_code explicitly rejected — isinstance(x, int) is True for bools, the classic subclass trap); non-done statuses unaffected. release('done') consults the same _drift_flags source as drift() (single source of truth for audit view and gate) and raises EvidenceError listing blocked indices — done-without-evidence and out-of-order minus waived; 'released' is never blocked. The only bypass is waive_drift(indices, reason): reason required, flagged steps only, one waiver per step, persisted on the attempt's new waivers_json column (in _SCHEMA plus a PRAGMA-guarded ALTER in _migrate for existing DBs), rendered by get_resume_state, readable via waivers(). Legacy pre-REQ-1 free-text evidence is demoted to unverified_evidence in drift output — honest migration note, not a retroactive release failure. Consequence worth recording: the write-time gate means done_without_evidence can no longer be produced through set_step, so tests seed that state via direct row writes (the legacy row shape it models). Tool boundary keeps core fail-fast and the model loop readable: update_execution_step converts EvidenceError to the actionable message (a rejected step records nothing), release_ticket's catch names the blocked steps and the waive path, and a waive_drift tool joins the toolset. Heads-up for #294 (takeover): step inheritance must carry waivers_json alongside steps_json, or a takeover would re-block on already-waived steps. Evidence: red-first per layer (ImportError on EvidenceError, then 6 tool-boundary failures), then full suite 980 passed / ruff clean / mypy clean (74 files).

#294/R80: death-verified takeover + step inheritance (DE-4, decision #99 claims-store-only). claim() gains a runs-table tier above the legacy heartbeat logic: the blocking attempt's session is checked against its newest runs row (same ordering as list_runs), and a terminal status — completed/failed/gate_aborted/interrupted, i.e. the R72 forensics verdict written by the worker finish, the 2s reaper, or boot reconcile — supersedes it immediately: no 900s staleness wait. The takeover (_take_over) marks the old attempt 'stale' and opens the new one with plan_json, steps_json (status + evidence) and waivers_json inherited wholesale (#293's heads-up honored: without waiver inheritance a takeover would re-block release on already-waived steps), plus superseded_attempt_id recorded on the new row for the audit trail. A runs row still 'running' blocks regardless of heartbeat — a busy tool call legitimately lags heartbeats, and the misidentified-dead race the tech design names is closed by making the run row authoritative — with the reaper/boot-reconcile guaranteeing a dead session's row goes terminal within seconds, so nothing waits on staleness in practice. The legacy path (attempt whose holder has no runs row — tests, manual tooling) is byte-unchanged: stale-after-900s marks stale with a fresh empty attempt, no inheritance; takeover is the death-verified path only, exactly the design's rejected-alternatives boundary ("heartbeat-staleness-triggered takeover" stays rejected). Discovery seam ExecutionStore.interrupted() lists dead-session claimed attempts in the workdir with resume anchors (done_count, next_step_index); the R71 first-turn kickoff renders them through kickoff.interrupted_claims_block (empty string when nothing is interruptible, so ordinary first turns are byte-identical; the block rides inside the kickoff text so split_kickoff still strips it and the UI shows the user's words). One disclosed deviation from tech design #2's "no DE-4 migration" sentence: recording the supersession link needs a column — superseded_attempt_id INTEGER in _SCHEMA plus the same PRAGMA-guarded ALTER in _migrate that #293 used for waivers_json; the alternative was no auditable link at all. Red→green TDD: 8 store tests (takeover parametrized over the four terminal statuses, waiver carry-through with a release after takeover, blocked-while-live, legacy-path-unchanged, discovery) + 2 kickoff tests (renderer empty case, engine first-turn names the interrupted ticket and stays strippable); 30 legacy execution tests untouched and green throughout. Evidence: full suite 990 passed / ruff clean / mypy clean (74 files).

#295/R80-3 (DE-5): operator kill-switch + steer files at the dispatch boundary — new operator_files.py: OperatorHalt (control-flow exception) + OperatorFilesToolset (WrapperToolset dataclass subclass: workdir field; call_tool checks stop_requested() BEFORE the call — AGENT_STOP present → OperatorHalt, no tool executes; peek_steer() BEFORE the call, super().call_tool(), then clear_steer()+append ONLY on a successful result so a steer written before a failing tool call is not consumed — it re-injects at the next successful boundary; [OPERATOR STEER] marker, 8000-char cap with explicit truncation note), operator_files_toolset() mirrors error_feedback_toolset's single-or-list shape. Wiring: engine._assemble_agent applies it OUTSIDE error_feedback_toolset (so OperatorHalt is never converted to ModelRetry — _raw_execute only intercepts ToolFailed/ModelRetry, verified in pydantic-ai 2.66 tool_manager.py); engine.run catches OperatorHalt → RunOutcome(status='halted') beside the GateRequired arm (status vocabulary 'complete'|'gate_aborted'|'halted'). Worker: _finish_run gains the halted branch — terminal {'type':'WORKER_HALTED','message':...}, end_status 'halted', end_code 1, returns end_code (was None); runner() captures halted=outcome.status=='halted' (original try shape preserved — _finish_run(outcome) stays outside the try); run() returns `0 if delivered and not halted else 1` (existing paths byte-identical: gate_aborted still exits 0 when delivered, exc path unchanged). TERMINAL_EVENTS gains WORKER_HALTED (sender stops, server SSE ends, tests pin). Frontend: WORKER_HALTED joins both App.jsx terminal lists (terminalSeen + settle block), status maps to 'stopped' (existing ■ title state; a halt is not an error — setError untouched), tour.ts narrates 'run stopped by operator (AGENT_STOP)', TracePanel colors it text-warning. Gitignore (REQ-5): scaffold._seed_operator_file_ignores — git repo → .git/info/exclude append (never a tracked file; .git must be a dir, worktree .git files fall through), non-repo → fresh .gitignore only when absent (existing .gitignore never touched — scaffold idempotence contract); seeding is deliberately silent in scaffold['created'] (the CODEGRAPH_BOOT scaffold_created contract is pinned by tests). claim_check RUNTIME_FILES += AGENT_STOP, STEER.md (commit messages naming them must not fail resolution). Race semantics pinned by test: stop file appearing DURING a tool execution does not abort that call (in-flight completes, next boundary halts) — matches cwc steer.sh semantics, documented in PRD REQ-5. No watcher thread: two stat()/read calls per tool call, the boundary the agent already crosses. Delegates/subagents are covered at the parent's delegate-call boundary (a halt fires between parent tool calls; an in-flight delegate completes) — honest scope note, not per-delegate-tool checking.

Evidence: TDD red→green — tests/test_operator_files.py 16/16 (seam matrix: stop/peek/clear units, wrapper passthrough/halt-before-execute/inject-once+consume/failure-preserves-steer/race pin/list acceptance + engine integration: halt mid-run → status 'halted', no-stop-file run completes byte-for-byte, steer reaches the MODEL (asserted via ToolReturnPart the scripted model sees) and is consumed for the follow-up run); tests/test_worker.py +4 (_finish_run halted branch → WORKER_HALTED + ('r1','halted',1) + return 1, ok-outcome returns 0 pin, TERMINAL_EVENTS contract, run() exits 1 on halt with healthy socket); tests/test_scaffold.py +3 (git check-ignore probe on a real repo, fresh .gitignore for non-repo, existing .gitignore byte-untouched). Full suite 1013 passed (one run showed 1012+1 living-doc failure: RESCUE.md App.jsx line count 683→688 updated, claim_check 55/55 after); ruff clean, mypy clean (75 files), vitest 195/195, vite build ✓.

#297/R80-5 (DE-3 remainder): the long-run sandbox lane - new lane.py: LongRunLane dataclass (workdir/name/tier/sandbox_ready/reason/policy); create() probes docker_usable once per run, calls the extracted sandbox.create_sandbox core with tier=container when Docker answers, and degrades honestly otherwise (docker absent / no git history / container start failed -> tier=host, sandbox_ready=False, reason text) - never raises, the run proceeds. sandbox.create_sandbox is the closure body promoted to module level (one creation core: the sandbox_create tool and the lane share it, so #292 contracts - loopback-only publish, no -e env flags, worktree mount only - hold for every creator; the existing pin test_container_run_publishes_loopback_only still passes); sandbox.remove_container extracted alongside (best-effort docker rm -f) and reused by lane.cleanup(), which runs in run()'s finally: the idle container goes at run end, the worktree/branch (the run's work product, branch codingdude/longrun-<run_id>) stays. Routing: build_shell_toolset gains lane=None - when lane.sandbox_ready the shell tool delegates the WHOLE command lifecycle (approval gating included) to lane.run -> exec_in_sandbox_dir (the R17 shared core; per-call timeout arg yields to the core's EXEC_TIMEOUT, registry/on_render are that core's existing gaps, disclosed); not-ready lanes fall through to the unchanged host path. Fix-loop test runs are shell work too: _run_fix_loop routes through lane.run and parses pass/fail from the core's exit-code summary (lane.exit_code_of). Honest labeling (REQ-3): LANE trace event at run start (tier/sandbox/degraded/reason - banner + tier line, trace + UI), the agent's instructions gain an Execution tier block (container name/branch/mount, or DEGRADED host warning), degraded runs carry lane_note on RunOutcome which the worker adds to the terminal event; container-tier runs need no note (every exec result already carries tier=container - the M5 measurement path: count tier lines in the trace). long_run plumbing: RunIn.long_run Literal[assisted,unattended]|None (unknown level = 422, fail-fast at request validation), server appends --long-run to the worker argv, worker argparse choices + engine_run_kwargs forward, engine.run raises ValueError on unknown levels (caller seam, never a silent default); absent flag = today byte-for-byte (pinned: no LANE event, no lane note, no tier line, shell result identical). sandbox_promote untouched - still always-gated (test_promote_is_gated GateRequired pin).

Evidence: TDD red->green - tests/test_lane.py 14/14 (tier selection incl. #292 argv pins, degraded reasons, cleanup keeps worktree, shared-core routing, exit_code_of parse; engine integration: container lane routes shell (model-visible tier=container), degraded host tier with lane_note + LANE event, no-flag byte-compat pin, unknown-level ValueError, fix-loop routes pytest -q through the lane; server: 422 on banana level, --long-run on the worker argv, absent adds nothing; worker kwargs forward). Full lane+sandbox+worker+server run 87 passed; ruff clean; mypy clean (76 files). Live-docker lane exercise (M5 percentage on a real daemon) not yet verified - requires Docker Desktop running; contracts covered by fakes at the _run/run_captured seams.

#296/R80-4 (DE-2): the evaluator pass, boundary-based - new evaluator.py WorkEvaluator + execution-store state. Marker syntax (defined HERE, pinned by test; #299's function tags join it): leading [tag] groups on a plan-step text - [milestone] flags a boundary evaluation, [function:<name>] carries the DE-7 tag; recognized only at the start, text kept verbatim, parsed at claim() into step keys, PRESERVED through set_step (which now merges {**step} instead of rebuilding, and returns the updated step so triggers can read flags - the pre-#296 rebuild dropped unknown keys, which would have silently un-flagged milestones on the first status write). evaluations_json column: _SCHEMA + PRAGMA-guarded ALTER (the #293/#294 pattern), legacy-db migration tested by constructing the pre-#296 table shape by hand. Store: record_evaluation/evaluations (append + read), EVALUATOR_CAP=3 (attempt-level, shared across release/fix/milestone triggers per decision #96), render_resume now the single get_resume_state body AND the NEEDS_WORK surfacing path - the latest NEEDS_WORK verdict's findings (file:symbol severity note) render into the next session's orientation read, closing the loop early. WorkEvaluator: gathers ticket contract (tickets row), plan + structured evidence, and the work diff - git diff HEAD PLUS untracked files with bounded contents (diff alone hides new work; strictly read-only, no git add -N index mutation; non-repo states 'grade from repo reads' rather than feeding raw stderr as a diff) - and grades with a FRESH read-only session (Anthropic's fresh-context evaluator): build_toolset(read_only=True) + ONE submit_verdict tool (structured verdict, no prose parsing), skeptical rubric in prompts/evaluator.md (grade against the contract not impressions; exit-0-vs-diff cross-check for evidence theater; file+symbol mandatory for NEEDS_WORK findings; PASS only when contract met AND evidence chain holds), usage billed to the parent session, request budget from delegation config. Honest defaults: no verdict submitted -> NEEDS_WORK (never a silent PASS); budget exceeded -> NEEDS_WORK with budget note; live-model finding prose keys (type/description/expected/verdict_detail) folded into `note` at the boundary so the render contract holds. Triggers (non-blocking until the long-run flag lands per the ticket): release('done') and milestone-flagged step completion auto-run one pass when the evaluator seam is set (plugins builds WorkEvaluator on the resolve_evaluator_model chain subagent -> main - PluginContext gained main_model from prepared.resolved; registry re-point comes in #299); no evaluator -> 'evaluation skipped' note; PASS already recorded -> no duplicate pass; cap exhausted -> evaluator NOT called, one persisted NEEDS_OPERATOR marker + explicit NEEDS_OPERATOR message (convergence alarm; the gate-card/terminal escalation wiring lands with #300's levels). evaluate_work(ticket_id) tool for manual passes. M2 calibration (acceptance item) EXECUTED against the live model (glm-5.3-flash via the standard config chain, probe .scratch/m2_calibration_probe.py): 5/5 seeded defects (subtract-not-add, mean denominator off-by-one, range off-by-one, doubled tax rate, wrong-return branch) graded NEEDS_WORK with correct file:symbol - exceeds the >=4/5 threshold; probe note: run all seeds inside ONE event loop (asyncio.run-per-seed trips the Windows Proactor loop-close race on the provider client - same class as the R7 harness incidents).

Evidence: TDD red->green - tests/test_evaluator_pass.py 20/20 (marker syntax matrix + start-only recognition + set_step survival, fresh-schema column + legacy migration, record/read/timestamp, cap constant, resume render of NEEDS_WORK findings, release/milestone/plain trigger matrix, honest no-evaluator skip, cap exhaustion -> NEEDS_OPERATOR + no further calls, evaluate_work manual pass persisted, WorkEvaluator scripted-model verdict persistence + no-verdict NEEDS_WORK + contract/evidence/diff carried in the session prompt, model resolution chain, replay-eval pipeline flags a seeded defect). Full suite 1047 passed; ruff clean; mypy clean (77 files). M2 live: 5/5 (probed, output quoted above in this file's session log; probe script kept in .scratch).

#298/R80-6 (DE-7a): function registry + per-function model config — LLM staffing by cognitive function on the existing model-config + delegation substrate. New functions.py (langs.py pattern, code-defined): FunctionSpec {name, tool_policy, overlay, recommended} for the fixed six (designer, architect, coder, debugger, evaluator, researcher); tool_policy is registry-locked (operator configures model + thinking only, never capability); overlay = per-function prompt overlay appended to delegation instructions; recommended = the manual/panel guidance string. resolve_function_config(config, name) is the ONE resolution seam: explicit [models.functions.<name>] entry -> subagent slot -> main slot (returns (model_name, thinking)); unknown name -> None (tool boundary turns that into ModelRetry). Config: FunctionModelConfig frozen dataclass {model, thinking}; ModelLineup.functions dict (default {} — absent config byte-compatible); load_config fail-fast (ValueError, the trace-deltas precedent) on unknown function name / unknown keys / model without provider colon / bad thinking level; ModelLineupIn gains functions (nested FunctionModelIn, extra=forbid, same validators) so PUT /config/models (#208) and per-project [models] overrides (#210) validate identically — project path keeps its warn-and-fall-back-to-global contract; save_models merge semantics flow through (null clears a function entry); models_payload adds functions + function_specs for the panel. delegate(function=...): build_delegation_toolset gains config; inside the tool, a named function resolves model via the injected model_resolver (plugins passes nothing -> lazy engine._model_from_name import, the worker #212 precedent; tests inject a stub) with fallback_base_url + providers, thinking = profile thinking (parse_thinking) else ctx thinking, gated by supports_thinking; researcher additionally gets the web toolset (registry 'web' policy — the delegation read-only contract stands: shell/edit/delegation stay ungrantable by config, the lock IS the safety property); overlay appended to instructions; _bill and DELEGATION_STARTED/COMPLETED carry the function tag; function=None is byte-identical to today. Evaluator re-point: plugins resolves [models.functions.evaluator] first (model via the same lazy _model_from_name, thinking gated by supports_thinking), falling back to resolve_evaluator_model's subagent -> main chain unchanged; WorkEvaluator._bill tags spend function_name='evaluator'. M6 cost attribution: usage table gains function_name (additive PRAGMA-guard ALTER, the #293/#294 pattern); record_usage gains keyword-only function_name=None; session_usage adds by_function (GROUP BY function_name) and function_name in by_request rows; NULL function_name = main-session spend (the six functions are delegation-side). Frontend: ModelsInfo gains functions/function_specs; ModelsConfig renders per-function model+thinking fields and the recommended-setup table; cost panel renders by_function when present. Manual: docs/manual/configuration.md gains the function-profile cookbook with the recommended-setup table. Impact audited: build_delegation_toolset callers (plugins + tests) — new params are keyword-or-positional with defaults; record_usage's 12 callers unaffected (new param keyword-only default None); session_usage consumers tolerate the new keys (optional chaining); /config/models PUT accepts the new optional key (extra=forbid updated).

Evidence (#298): TDD red→green — tests/test_functions.py 28/28 (registry contents, locked policies with the delegation-contract assertion, resolution chain explicit→subagent→main, load fail-fast matrix, ModelLineupIn validation matrix, save_models round-trip + null-clear + unknown-function rejection, project override flows + invalid-falls-back, models_payload functions+specs, usage function tag + by_function grouping, legacy-DB migration), tests/test_delegation.py +7 (profile model used, unknown function → ModelRetry, overlay reaches the subagent via instruction_parts — the FunctionModel seam where instructions actually surface —, researcher web tools, function-tagged billing, events carry function, function=None byte-compat), tests/test_evaluator_pass.py +5 (profile resolution incl. supports_thinking gate on/off, absent-profile (None, None), evaluator bills with function tag, plugins wiring through monkeypatched engine._model_from_name). Full suite 1087 passed (1047 + 40 new), ruff clean (2 import-sort autofixes), mypy clean (78 files), vitest 195/195, vite build ✓, eslint clean.

#299/R80-7 (DE-7b): phase sequencing — function-tagged sessions with handoff. Marker syntax was already pinned by #296 ([function:<name>] leading tags, parsed into step keys at claim); this ticket consumes it. Store: ExecutionStore.next_phase(session_id) returns {ticket_id, attempt_id, function, step_index} of the FIRST non-done TAGGED step across the session's claimed attempts (None when the remaining work is untagged — main profile); phase_handoff(next) composes the get-up-to-speed artifact: phase header + ticket contract line + render_resume (steps, evidence, drift, evaluator findings). Engine: PhaseTransition {function, model, thinking, overlay, handoff} built by _detect_phase — transition fires when target (next_phase's function or None) != the session's recorded phase (sessions.phase, additive PRAGMA-guard column; NULL = main); untagged-forever sessions never transition (byte-compat, pinned). On transition: _prepare_history overrides the model with the profile model (engine _model_from_name seam, thinking gated by supports_thinking), WIPES the session's messages (replace_messages — the session row keeps identity so the claims-store session_id join and the UI's live session survive; the model's message store is what resets), traces PHASE_START {function}, records the new phase; _assemble_agent appends the registry overlay to instructions, seeds the run prompt with the handoff artifact ahead of the user's words (history-faithful, same shape as the R71 kickoff ride), and suppresses the kickoff block (the handoff IS the orientation — empty history would otherwise re-fire it). Return-to-main transitions (tagged phase ends, next step untagged / attempt complete) reset to the standard main-profile model — the caller's model argument is honored there. Claim approval visibility: claim_ticket's result names the staffed functions in plan order ('staffing: designer -> coder -> evaluator'), riding the live TOOL_CALL_START the operator already sees. UI: PHASE_START colored in TracePanel. Deliberately not built: no orchestrator layer, no mid-session swaps (rejected in the tech design), no new session rows (would break the death-verification join on session_id). Tests: tests/test_phase_sequence.py (new sibling file — test_execution.py is uniform CRLF and the edit tool normalizes, R66 lesson).

#299 evaluator-pass fix (release evaluation returned NEEDS_WORK — real finding): next_phase originally returned the first non-done TAGGED step, skipping non-done untagged steps — so a fresh mixed plan fired the coder boundary immediately and its untagged prefix would have run under the coder profile after a context reset, contradicting "untagged phases continue on main". Fixed: next_phase returns the FIRST non-done step overall with its tag (None = main) — the phase follows the work, so the boundary fires only when the work reaches the tagged step. Pinned at both seams: test_next_phase_follows_the_work_not_the_first_tag (store) and test_mixed_plan_prefix_runs_on_main_then_boundary_fires (engine: prefix run on main, boundary after prefix completes). Full suite 1101 passed.

#300/R80-8 (DE-6): long-run flag, levels, publish cycle — the composition ticket. Reuses #297's plumbing (RunIn.long_run validated 422, worker argv, engine.run ValueError, lane creation) and composes the switches. approvals.ApprovalPolicy gains `mode` (None|assisted|unattended) and `publish_authorized`; decide() matrix: yolo unchanged APPROVED-all; unattended → APPROVED-all (full-off, distinct flag per decision #100); assisted → NEEDS_GATE auto-approves EXCEPT the always-gated tier (DENIED stays DENIED → the existing always=True gate path raises the card/aborts — decision #101's scoped list); no-flag runs: the existing matrix byte-for-byte. The engine derives mode from the run request (approvals.mode = long_run at run start) — one source of truth. New longrun.py: level validation + the PRD risk digest lines (remote-publication line included when the publish cycle is authorized) + the publish-cycle seam: branch naming (codingdude/longrun-<runid>), preauthorization rules, and findings_from_gh — CI/reviewer feedback parsed into structured {source, author, file?, note} DATA (never executed as instructions). Run-start: LONG_RUN trace event (level, tier from the lane, publish authorization state, risk digest) — the banner; enablement persisted on the runs row (long_run column, additive migration; record_run_start keyword param — existing callers unaffected) and /health echoes the newest running run's level. Publish authorization: unattended pre-authorizes from the flag (recorded in the LONG_RUN event + runs row); assisted emits ONE gate card at release('done') convergence via the existing pending-gate machinery (policy.ask) — approval sets policy.publish_authorized. Scope pins enforced in the git toolset, not docs: a preauthorized push runs ungated ONLY for codingdude/longrun-* branches (main is unreachable by construction; force-push has no parameter; draft→ready and merge have no tools) — anything else falls through to the unchanged always-gated path; gh pr create gains --draft on the preauthorized path. assisted evaluator blocking: build_execution_toolset gains evaluator_blocking (mode is not None) — release('done') requires at least one PASS verdict on the attempt (NEEDS_WORK → blocked with the fix path; cap exhaustion already escalates NEEDS_OPERATOR; milestone passes feed the same gate). Docs: manual long-run section with the yolo/long-run conceptual split. Tests: tests/test_longrun.py — decide matrix incl. byte-compat, engine mode derivation + LONG_RUN event + runs metadata + /health echo, release blocking matrix, publish scope pins (main refused by prefix, non-longrun branch keeps the gated path, draft flag), findings parser pure matrix. Live-remote end-to-end (scratch-repo push → real CI finding → fix loop) needs a real remote + gh auth: covered here by fakes at the run_captured/_gh seams, disclosed unverified-live (the lane/M5 precedent).

#300 evaluator-pass fixes (release evaluation returned NEEDS_WORK — three findings, all real): (1) the findings parser had no consumer — new `publish_findings(pr_number)` tool in the git toolset: pulls the draft PR's reviews/comments via gh (ungated only under an authorized publish cycle, otherwise always-gated), parses through findings_from_gh, and returns the findings as DATA with the verify-against-contract + evaluator-regrades framing; this is the fix loop's input seam — the agent fixes, re-pushes under the same authorization, re-runs evaluate_work, bounded by the attempt cap. (2) the manual described an automated loop that didn't exist — rewritten to describe exactly the shipped surface (publish_findings → verify → fix → re-push → evaluate_work → cap), with the live-remote end-to-end disclosure kept. (3) UI copy for the yolo/long-run split — the Prompt composer's yolo title now names it the approval-policy switch and a 'long runs ≠ yolo' hint carries the distinction. Tests: test_publish_findings_authorized_parses_data (payload parsed, scope honored) + test_publish_findings_unauthorized_is_gated; full suite 1124 passed, ruff clean, mypy clean (79 files), vitest 195, build ✓.



## R82 audit-evidence window widening (#312)

Follow-up to #310 flagged during the R82 review: the claims auditor's evidence extraction read only shell/run_coverage results, kept the FIRST ~120 chars of each (inside a 300-char cap), and capped the whole window at 4000 - so gate verdicts ('7 passed', 'clean') sitting at the END of long outputs were invisible, and evaluator verdicts (evaluate_work / submit_verdict tool results) were structurally excluded. Live symptoms: the auditor repeatedly challenged true claims ('ruff clean', 'mypy clean (79 files)', 'Evaluator verdict: PASS') because no evidence reached its prompt. Design (one seam, no new modules): _AUDIT_EVIDENCE_TOOLS frozenset {shell, run_coverage, evaluate_work, submit_verdict}; per-entry TAIL slice of 600 chars (_AUDIT_ENTRY_CHARS) - tails carry the verdict lines; overall window raised 4000 -> 12000 (_AUDIT_WINDOW_CHARS) with newest entries surviving the cap, matching how a final summary cites its most recent checks. Extra fix surfaced by the new unit seam: the retry half crashed on history=None (None + list TypeError) - now (history or []). Seams (pre-declared): engine.run end-to-end audit prompt (shell-tail test through a real shell tool call) and PostRunPipeline.verify_claims with seeded ToolReturnPart messages (verdict-tool visibility, window bound with newest-kept/oldest-evicted assertions). Frontend untouched - no UI surface (note #21 assessed). Evidence: RED 3 failed rc=1 (each failing for the predicted reason), GREEN 17 passed in tests/test_post_run_claims.py, full suite 1148 passed (10m58s), ruff clean, mypy clean (79 files), claim_check 55 passed.
#312 review-round fixes (pre-push review on c19464f: standards 2 x informational, spec 3 x yellow; all three yellow findings verified real against the source): (1) auto-release evaluation verdicts ride on release_ticket/update_execution_step tool results and delegated sub-agent evidence arrives as the delegate tool's final return - all three names added to _AUDIT_EVIDENCE_TOOLS, closing the exact live defect ('Evaluator verdict: PASS' challenged) on every carrier, not just the manual evaluate_work path; verdict test extended to seed all four carriers (RED 1 failed rc=1 with release_ticket filtered out, then GREEN). (2) submit_verdict disclosed as defensively inert: its ToolReturnPart never persists today (the evaluator agent's messages are throwaway; the verdict lands in evaluations_json), kept in the set as an evidence-shaped name, disclosed in the constant comment. (3) honest-trade disclosure: for entries longer than the 600-char budget the leading 'exit code: N' header falls off (the old head slice always kept it); verdict lines at the tail carry pass/fail, and silent-success commands (empty output) keep their header whole. (4) claim_check.md prompt wording widened from 'every command' to the verification-bearing tool classes the window now carries (command runs, evaluator verdicts, delegate reports), with the evaluator-verdict example added to the unsupported-claim list.

## R83 composer model picker + R84 provider catalog & guided settings

R83 (#USABILITY-1, commit 4e0e2e2): the R81 composer picker was an `<input list>`+datalist; Chromium filters datalist suggestions against the input's own value and App.jsx persists every pick to localStorage['cd-model'] (App.jsx:79 restore, :125 persist) — a persisted slot booted pre-filled and the dropdown offered only matching entries (live-probed symptom: locked to 'fallback'; the exact filter rule is browser-native, labeled suspected-not-captured, fix independent of it). Design (one seam): modelpick.ts gains pickerSelection() — which option a real `<select>` highlights, mirroring resolveModelSend's send decision (null slot → default highlight, unknown literal → custom, no /models payload → custom with text kept visible; one truth for send and highlight); Prompt.jsx renders ModelPicker — native select (cannot filter) + visible 'default (main)' reset + 'custom…' revealing the free-text provider:model input. Seams pre-agreed via approved plan (modelpick.test.ts; no React component tests in repo — UI verified by build + live probe reproducing the locked state, then all 5 options + default-reset clearing localStorage). vitest 207 passed (12 modelpick, 5 RED-first).

R84a (commit 256703d): PROVIDER_CATALOG in config.py — curated add-provider entries, every fact verified against the INSTALLED pydantic-ai 2.66.0 provider sources (env-var names, canonical base URLs, dump script in .scratch/provider_facts.py), not memory: entries whose provider module needs an optional SDK the venv lacks (groq/mistral/cohere/xai/bedrock) deliberately absent — an unloadable entry fails at exactly the run it was configured for; 'custom' is the escape hatch. models_payload +='provider_catalog' (additive); verify_provider_keys smoke falls back to the catalog's canonical endpoint for entries without stored base_url (aggregators now testable, 'mystery' path unchanged). Latent bug surfaced: pydantic-ai GitHubProvider reads GITHUB_API_KEY only (no GITHUB_PAT fallback) while legacy storage injects GITHUB_PAT — [providers.github] without base_url raised at run time; catalog github entry carries env_var=GITHUB_API_KEY + models.github.ai endpoint (new entries correct, existing configs untouched; _LEGACY_ENV_VARS unchanged for compat).

R84b (same commit): ModelsConfig rebuilt from one scroll into numbered guided sections in dependency order — 1 Providers (catalog select pre-fills the single write path: name/base_url/env_var from the entry, key auto-focused, entry note shown; Custom keeps free text; guidance states providers-first because a slot can only bind a model its provider reaches) → 2 Model lineup (per-slot hints; Z.AI coding-plan note moved under the fallback fields it concerns) → 3 Function staffing (copy tightened) → 4 Advanced (thinking/limits in <details>). Provider rows became stacked cards after the pixel gate caught the single-row layout wrapping into mush at dock width (probe: scrollWidth==clientWidth post-fix). Invariants kept: hooks unconditional before early return (#310), SECRET_MASK round-trip, PUT merge-not-replace contract. Evidence: pytest 85 passed scoped (4 catalog tests RED-first), ruff + mypy clean (79 files), vitest 207, build exit 0, live panel probed (sections/hints/guidance render; catalog list degrades to Custom until server bounce carries provider_catalog — disclosed).

## R85 wireframes — DSL v1 + emit_wireframe (#313)

Backend tracer under PRD #2 / tech design #3 (frontend renderer is #314): the artifact pipeline gains kind 'wireframe' at the existing seams — zero new endpoints, zero DB migrations. Design: per-kind validation dispatch at the _emit chokepoint — _EMIT_VALIDATORS = {'wireframe': _validate_wireframe}, module-level and keyed by kind so future kinds slot in without touching _emit again; store method emit_wireframe(payload, title) → _emit('wireframe', ...); tool registered in build_artifacts_toolset (signature unchanged, so its callers are unaffected; existing kinds have no validator, so their behavior is unchanged; the server's list/SSE/respond endpoints are kind-agnostic and untouched). Validation contract — strict structure, tolerant content: version == 1; screens a non-empty list of objects; unique non-empty string ids; string title; non-empty template string; regions[] non-empty with unique names, each matching a grid-template-areas token (quoted rows and '.' filler tolerated); flows[] edges whose from/to must reference known screen ids, trigger/label optional; widget/label/notes must be strings when present. Tolerance: unknown widget values and unknown extra fields pass through (the renderer degrades them to generic boxes — REQ-2); missing flows = a legal single-screen pack. All violations batch into ONE ValueError listing every problem, so the agent self-corrects in a single turn. The tool docstring carries the DSL v1 contract + widget vocabulary v1 (nav, header, form, table, list, text, chart, actions, tabs, image, code, placeholder — closed in docs, open at runtime) until the #315 authoring skill lands. respond() untouched: wireframe inline edits ride the generic non-choice branch ({"content": "<edited DSL json>"}), exactly the design's "existing respond/feedback path, untouched".

Tests at the pre-agreed seams (tech design #3 tests line) live in a NEW tests/test_wireframes.py — feature-scoped module, deliberately not appended to test_artifacts.py (mixed-EOL / edit-gate lesson): valid round trip; unknown-screen flow reference; the batching test seeds version/id/title/template/region/flow violations at once and asserts all 8 problem fragments appear in the single ValueError; tolerance cases (unknown widget, unknown extra fields, single-screen pack without flows, '.' filler areas needing no region); non-object payload; toolset emission with the id round-tripped through get_artifact_feedback; respond path carrying an edited DSL document. Evidence: RED 9 failed rc=1 (AttributeError/KeyError — seam absent), then GREEN 9 passed; the pre-push review (two-axis, both PASS, zero blockers) closed its one actionable finding — every remaining violation class now has its own test (empty/malformed screens and regions, bad or nameless regions, non-string optional fields, malformed flows, bool version with True == 1 guarded explicitly) and its duplicated optional-strings loop extracted into _check_optional_strings — for 15 passed; scoped regression (test_artifacts.py + test_feedback_round1.py) 25 passed; ruff clean (two F841 unused locals fixed pre-green — one converted into a pending-feedback assertion rather than deleted), mypy clean on the touched module; full suite 1167 passed (9m55s). Interview decisions (2026-11-09, all 12 settled across two grilling rounds): Q1a agent-driven, user-steered; Q2c lo-fi neutral grayscale default; Q3a the existing Artifacts tab as the surface; Q4a integrated flow map; Q5a+c chat revision loop plus inline editable DSL source; Q6b "implement this screen" handoff; Q7b dedicated frontend renderer fed by a structured DSL (the user's explicit "Q7 must be b" override of the emit_html recommendation); Q8b redesigns included, not just greenfield; Q9a grid-region DSL with version field and tolerance; Q10c strict backend validation + defensive frontend render; Q11a theme/mode prop reserved from day one, token wiring deferred; Q12b per-screen Implement button. Revision semantics: agent revisions re-emit whole packs (newest-first); user inline edits ride the existing respond/feedback path — no schema migration. Sequencing note for #314: until WireframeView ships, a wireframe artifact falls into the Artifacts panel's generic markdown/draft branch (its payload has no markdown key), and respond stays content-shaped by design — any kind-aware respond validation belongs to #314's contract, not this tracer.

#314 (R85) — WireframeView: defensive frontend renderer. Frontend tracer under tech design #3 (backend seams are #313): pure seam `frontend/src/wireframes.ts` exports `parseWireframe(payload: unknown) → WireframeVm {ok, screens, flows, problems}` — never throws; `ok` is true iff version === 1 (screens suppressed otherwise); malformed screen/flow entries are dropped and counted into problems ('dropped a screen with no id', 'dropped a malformed flow entry', 'no usable screens in pack'); every field coerced via typeof-checks so a truncated or hand-mangled payload renders as a warning line, never a crashed tab (Q10c: strict backend validation + defensive frontend render — the two halves meet at this seam). `frontend/src/WireframeView.jsx` is a thin consumer: per-screen CSS grid via inline gridTemplateAreas (missing/empty template → natural single-column fallback; unknown gridArea names auto-place — CSS degradation is the defense, no template validation duplicated client-side), dashed neutral borders per Q2c lo-fi grayscale, widget tag shows vocabulary names or '?widget' for unknowns, flows listed as from → to lines. Artifacts.jsx gains one kind branch ahead of the pending-status fallback; wireframe stays out of ACTIONABLE (artifacts.ts), so chat inline cards are untouched. Tests (frontend/src/wireframes.test.ts, the artifacts.test.ts precedent — no RTL in house, all component logic rides pure seams): valid pass-through, unsupported version, garbage inputs (null/primitives/arrays/objects), malformed-entry dropping, field coercion, truncated pack. Evidence: RED rc=1 (seam module absent), GREEN 6 passed; full vitest 213 passed (26 files), eslint clean, vite build ✓ (25.75s). Zero backend files touched — #313's respond contract stands as designed. Review round (evaluator NEEDS_WORK, both findings verified legitimate): (1) Q11a's theme/mode prop was missing — now `theme = 'lofi'` in the signature, unknown values render lofi with a visible 'renderer: unknown theme …' note, and Artifacts.jsx passes `theme="lofi"` explicitly; (2) the claimed render/routing coverage did not exist — added a smoke gate via `react-dom/server` renderToString (react-dom is already a dependency; no RTL introduced, .ts test file using createElement like the house's no-JSX-in-tests convention) asserting real DOM output for screens/regions/widget-tags/flows, garbage-payload degradation, theme default + unknown-theme note, and Artifacts.jsx kind routing through a new SSR-safe `initialItems` test seam (useState initializer, default [] — production path unchanged; effects don't run under SSR, so no EventSource leak). Evidence: RED 2 failed (exactly the two gaps), GREEN 10 passed scoped; full vitest 217 passed (26 files), eslint clean, vite build ✓ (19.24s).

#316 (R85) — flow map + click-to-focus. Pure seam: `applyFocus(current, screenId)` (toggle table: focus from null, re-click clears, other screen moves) — spec'd independently of the DOM. Component: WireframeView gains `initialFocused` test prop (the initialItems pattern — SSR smoke can seed state; production callers pass nothing), per-screen focus state resets on payload identity change (a re-emitted pack revision may carry different screen ids), screens click-to-focus via their title button (`aria-pressed`, `data-screen`/`data-focused` attributes, accent border when focused), and each flow line became a button — clicking a flow focuses its destination screen (navigation semantics), flows touching the focused screen render accent + `data-focused` so the map shows which edges are live. Q2c honored: focus is interaction feedback (accent), base palette stays grayscale. Evidence: RED 4 failed (applyFocus absent, no initialFocused) → GREEN 15 scoped; full vitest 222 passed (26 files), eslint clean (lesson: an eslint-disable for 'react-hooks/exhaustive-deps' errors when the plugin isn't installed — removed, rule not enforced here), vite build ✓ (19.09s). Contract round (evaluator NEEDS_WORK — verified legitimate against tech design REQ-4: "`WireframeFlowMap` component (SVG node-link), click-to-focus via scrollIntoView"; the first round had built focus interactivity on the flat flow list instead of the designed node-link map): `frontend/src/wireframes/WireframeFlowMap.jsx` now renders the SVG overview — layered layout from a new pure seam `layoutScreens(screens, flows)` (longest-path layering, cycle-capped relaxation so a→b→a can never hang, input-order rows, {layers, pos} with column=x/row=y grid), screens as clickable rects (`data-map-node`, title labels), flows as bezier edges with arrowhead marker + trigger/label text at the midpoint (`data-map-edge="from:to"` — ':' not '->' because React HTML-escapes '>' in attributes), click node = toggle focus, click edge = focus destination; focused node and all edges touching it render accent. WireframeView embeds the map as the flows section (the flat textual list is gone — the map carries the same trigger/label data) and implements the scrollIntoView half: screen canvas boxes keep refs, a focused-change effect smooth-scrolls the focused box into view (SSR never runs effects, so browser-only by construction). Evidence: RED suite-absent → then 3 failures caught real spec bugs before they shipped (y is row-within-layer not depth; '>' escaping; edge label precedence trigger-over-label) — fixed the tests to match the design, GREEN 21 scoped; full vitest 228 passed (26 files), eslint clean, vite build ✓ (19.24s).

#317 (R85) — implement handoff (REQ-7). New pure seam `frontend/src/composerPrefill.ts`: `registerComposerPrefill(fn | null)` / `prefillComposer(text) → boolean` (the exported store setter the design names; exclusive registration, honest false when no composer is mounted) and `implementPrompt(screenTitle, packTitle, artifactId)` producing the exact REQ-7 directive. `Prompt.jsx` registers its text setter on mount and clears on unmount (the only writer of the slot — no stale setState into an unmounted composer). `WireframeView` gains the per-screen `implement` button (Q6b/Q12b, `data-implement="<screen id>"`): clicking prefills the composer; sending remains the user's act. `Artifacts.jsx` passes `pack={{title, id}}` so the directive can name the pack and artifact id. Sending a prefilled prompt goes through the existing composer → onSend path unchanged. Evidence: RED 1 failed (no button) — with an honest loop slip recorded: composerPrefill.ts was written before its test file (the module tests passed immediately; the component wiring carried the real RED); GREEN 22+5 scoped, then one more catch: the handoff describe referenced TWO before it was hoisted to module scope — hoisted, GREEN; full vitest 233 passed (27 files), eslint clean, vite build ✓ (19.36s). Contract round (evaluator NEEDS_WORK): the directive literal now carries the ticket's terminal period — the quoted template is exact text and the test locks the corrected string; ledger evidence re-recorded against the claim's actual plan indices (explore → RED → GREEN → gates → commit). Final gates: vitest 233 passed (27 files), eslint rc=0, vite build ✓ (19.07s).

#315 (R85) — wireframes authoring skill + revision-loop verification. TDD applied to documentation (writing-skills): RED = two untrained delegate runs (read-only sub-agent, same brief) produced pack-shaped output WITHOUT the skill — structurally the shape passes _validate_wireframe (the emit_wireframe docstring teaches the DSL), but behavior had real gaps: run 1 invented a nonexistent mechanism ("paired before/after packs for a Renders-panel comparison view"), neither knew the revision etiquette (inline edits are requirements; re-emit whole pack newest-first) nor the handoff directive format, and read-current-screen-first stayed vague instinct. GREEN = `.codingdude-seed/skills/wireframes/SKILL.md` (house JSON-header format; when-to-propose, read-first-with-cited-keeps/changes, lo-fi structure-over-polish, name-only-real-mechanisms rule, compact DSL v1 reference, revision etiquette, handoff format, mistakes table, Success Signal). Committed BEFORE the GREEN delegate (the delegate-environment quirk: sub-agents see committed state only — an uncommitted skill is invisible to the test). GREEN re-run: verbatim compliance — read-first + keeps/changes citation, `get_artifact_feedback` before re-emission, whole-pack newest-first, never-a-delta, no invented mechanisms — and its pack passed `_validate_wireframe` FIRST TRY (mechanical probe, .scratch local). No code changed: skill is static content; vitest re-run 233 passed (27 files) confirms the tree untouched. Contract round (evaluator NEEDS_WORK — the mandatory 'verify end-to-end in a live session: emit → inline edit → revised pack' had no evidence; the vitest run presented was unrelated-seam theater): the loop now exists as a PERMANENT regression test, `tests/test_wireframes.py::test_revision_loop_emit_edit_reemit` — through the real agent-facing toolset (emit_wireframe → get_artifact_feedback) and the real user-facing respond path (content branch), asserting the revised pack lands newest-first with the user's edit incorporated, the original artifact keeps the edit on record, and the new pack starts pending. Honest note: it passed first run — the loop pre-exists from #313's seams; the test's job is pinning the contract, not driving new code. Evidence: scoped pytest 16 passed (33.92s), ruff clean; vitest 233 unchanged.

#318 (R85) — manual wireframes section + worked example. New `docs/manual/wireframes.md` (the manual's per-concern split style): what a pack is (DSL v1, screens/flows, one-error validation + tolerance), reading the flow map (click node/edge to focus, focused canvas scrolls into view, re-click clears), inline DSL editing (edits are requirements; whole-pack re-emission newest-first), implement handoff (button prefills the composer directive, sending stays the user's act), and the lo-fi/styled distinction stated honestly — the `theme` prop exists with default `lofi`; themed modes are future, not shipped. Worked example: the "design the config screen and its flow" demo from PRD #2's success metrics, walked end to end (emit → click-to-focus in the map → inline rename → revision incorporating it → implement). Cross-linked from panels.md's Artifacts section. Every claim mechanically verified: the example pack passes `_validate_wireframe` (probe in .scratch, local-only), both backticked doc paths resolve, `claim_check` rc=0 on both touched files.

#320 (R86) — consolidated R83–R85 batch review fixes (2 blockers + dedupe/doc drift), from the two-axis code review over the parked range. Blocker 1, conditional hooks (#310 crash class): `WireframeView` ran useState/useEffect before the `if (!vm.ok)` bail and useRef/useEffect after it — a mounted instance flipping valid↔invalid changes hook count and React crashes. All hooks hoisted above the bail (scroll effect guards on `vm.ok`, deps `[focused, vm.ok]`). The suite is SSR-smoke (no DOM rerender) and there is no react-hooks eslint plugin, so the guard is a static ordering test: every `useState(`/`useRef(`/`useEffect(` call must sit before the bail string (RED proved: hook offset 900 vs bail 416). Blocker 2, REQ-6 inline-edit half: the wireframe branch short-circuited to `<WireframeView/>` with no editor, yet manual + SKILL claimed inline editing worked and the e2e revision test bypassed the UI via `store.respond`. The branch now offers the same drafts+save seam as the spec editor — textarea pre-filled with `JSON.stringify(payload, null, 2)`, gated to `status === 'pending'`, saving posts `respond(id, {content})` (backend already accepts it — `respond`'s else-branch validates any non-choice kind; `test_respond_accepts_inline_edits_on_a_wireframe` covers the contract). SSR asserts presence + pending-gating; the click→respond handler reuses the spec editor's exact shape. Bugs: `parseScreen` warned "dropped a screen with no id" while still rendering the screen with `id: ''` (duplicate-key risk) — now drops for real, matching flows; `WireframeFlowMap`'s `focused ?? inner` conflated an explicit parent null-clear with the standalone fallback, so a stale inner id kept the map marked and the next click toggled the wrong way — `controlled = focused !== undefined` now separates the two (`??` never fires on explicit null). Dedupe: `pickerSelection` restated `resolveModelSend`'s whole cascade — one `classifySelection` (default/slot/literal/no-models) now decides; both public functions are faithful mappings, the R83 "no-payload highlights custom" UX choice lives as a named branch, and a contract test asserts highlight and send decision agree per class (existing #307 tests untouched, all green). Provider smoke: `_LEGACY_SMOKE_URLS` + the `name == 'zai'`/`'github'` special cases are gone — `PROVIDER_CATALOG` gains `smoke_url` (zai, deepseek), `smoke_profile` (github: PAT proven via GET /user, not a chat POST), `smoke_prefers_fallback_base_url` (zai's coding-plan split, the same nuance `_lineup_warnings` flags); `verify_provider_keys._result` is fully table-driven with a fail-fast guard on a profile entry lacking `smoke_url` (mypy). Behavior preserved — existing transport-injection tests unchanged and green; two new tests pin the github probe shape (GET, no body, exact URL) and the catalog-driven URLs. Pins/docs: widget vocabulary v1 now has a consistency test binding the three real sites (emit_wireframe docstring, SKILL.md, frontend WIDGETS set — the review's "manual" fourth site was an overcount; the manual only shows examples); ROADMAP R83/R84 entries marked done with Shipped lines, all three R83/R84/R85 entries carry the AGENTS-mandated `Audience:` line; the R84 spec partial (lineup assignment shipped as free text, not a reachable-model picker) is honestly recorded and tracked as #321. Corrections to the review before acting: the widget list has three sites not four; github's profile-GET behavior ignores a stored inference base_url (the refactor preserves that, not a straight base_url fallback). Evidence: RED→GREEN per unit (hooks 1 fail → green; parseScreen+flowmap 2 fail → green; edit UI 2 fail → green; classifier import-fail → green; config tests new, catalog suite green; pin green-by-design, disclosed). Gates: vitest 241 passed (27 files), eslint rc=0, build ✓ (24.25s); full pytest 1173 passed, 1 skipped (9m32s), ruff clean, mypy clean (79 files); scoped re-verify after the mypy guard: 45 passed. arch_lint: no finding names a #320-touched file; output is pre-existing classes (stale longrun worktree duplicates, tests private-access family, ADR contradictions/stale waivers) — disclosed, not waived, R86 bookkeeping territory.

#322 (R86) — full upstream ss-* family shipped + file-granularity seed backfill, from the user-requested registry audit. Method first: a registry-integrity test pair (`tests/test_seed_integrity.py`) makes the #319/#322 bug class mechanically impossible — every backticked `ss-*` token in a shipped SKILL.md must resolve to a shipped skill dir (two curated escape sets, each entry documented: `HELPER_CLASSES` = recipe-generated CSS helpers that share the prefix; `DELIBERATE_ABSENCES` = skills intentionally unshipped that routing prose must stay able to name, currently `ss-learn` only), and every relative `.md` link in a shipped SKILL.md must resolve to a real file. RED was richer than the manual audit: the audit found 6 dangling names, the test found 11 (ss-score to ss-review/ss-motion, ss-setup to ss-update/ss-component/ss-reference, ss-tokens to ss-component/ss-pattern, styleseed to ss-learn/ss-studio/ss-audit/ss-update, on top of ss-lint to ss-review/ss-a11y/ss-audit, ss-build to ss-reference, frontend-design to ss-copy). Scope correction discovered mid-flight: the 15 upstream workflows route to each other in their When-NOT-to-use sections, so shipping only the referenced 10 would have re-created the bug one layer down — "full family" honestly means all 15 missing workflows (22 upstream minus 7 shipped). Shipped: ss-a11y, ss-audit, ss-component, ss-copy, ss-dial, ss-feedback, ss-flow, ss-motion, ss-page, ss-pattern, ss-reference, ss-restyle, ss-review, ss-studio, ss-update — each SKILL.md adapted from upstream WORKFLOW.md (frontmatter to JSON line 1 per house format; slash commands to backticked skill names; $0/$1/$ARGUMENTS kept per ss-lint/ss-tokens precedent; "CodingDude notes" footer with MIT provenance and per-skill reality notes). Verbatim imports (byte-identical, from a shallow clone): 8 ss-reference scripts, studio-run.mjs + studio references, 3 ss-update scripts + preflight + upgrade-notice, applied-checks.md into the existing ss-verify (the file ss-review/ss-audit link to), engine docs placed where their consumers live (UX-WRITING to ss-copy; PRODUCT-PRINCIPLES/RULESETS/ADAPTERS/REFERENCE-COMPILER/cases-README to ss-reference; STUDIO-PIPELINE + PRODUCT-PRINCIPLES to ss-studio; DESIGN-LANGUAGE to ss-flow and ss-feedback; PRESETS to ss-restyle). Revision discipline: our ss-resolve snapshot is NOT current (4 of 6 spot-checked files differ from upstream), and upstream's own ss-update forbids mixed-revision payloads — so the newer resolver extras (spacing scripts, recommend-spacing.mjs) were NOT imported into ss-resolve; ss-dial ships references/spacing.md (pure doc, 12KB) in its own dir and its body gates the proposal script on engine revision. ss-update's body is honestly re-scoped for CodingDude: install channel here is the seed backfill (add-missing, never overwrite), so upstream npx/marketplace refresh steps and the consolidation script against upstream's unified layout are marked not-applicable; an update-available verdict routes to "tell the user, let them update the vendored seed as a deliberate change". styleseed's router list no longer claims ss-reference/ss-studio/ss-audit/ss-update are "Not installed" (they now are); ss-learn stays listed as deliberately absent with the report-and-route protocol. writing-skills gained its long-missing companion testing-skills-with-subagents.md (the SKILL.md linked it; upstream never published the file — 0 search hits; authored from the skill's own methodology: pressure-scenario design rules, the five pressure types, plugging-holes loop, micro-testing with no-guidance controls, meta-testing). Second code change, second propagation gap: seed.py backfill was child-granularity, so a file added to an already-user-owned skill dir never reached existing homes (exactly the applied-checks.md and companion cases) — `_backfill_files` (recursive add-missing, file-vs-dir collision guarded by target.is_dir()) now runs inside existing children; the never-overwrite invariant is unchanged and test-pinned both ways (companion arrives, user's edited SKILL.md/NOTES.md byte-identical). Known limit, disclosed: seed-level corrections to files the user already owns (styleseed's routing list, ss-lint's body) reach fresh installs only; per the design, user-owned files are never overwritten. RED evidence: 4 tests failed (2 backfill, 2 integrity) before code/skills; one test-side fix during RED (findall tuple bug) and one wrong expectation corrected against the implementation's correct no-op behavior (documented, not silent). GREEN: integrity pair 11 passed; full gates pytest 1179 passed, 1 skipped (9m22s), ruff clean, mypy clean (79 files). Registry: 51 to 66 skills.

#321 (R86) — lineup slot picker: reachable-model suggestions for the config screen's `provider:model` fields (the R84 spec partial, shipped as prefix-suggest free text). Design, confirmed with the operator (Q1–Q4): hybrid source (live fetch, free-text fallback), datalist upgraded in place (input stays the single write path per R84b), slots + per-function fields both covered, native providers stay free-text. Backend: `list_provider_models(config, timeout_s=10.0, transport=None)` in config.py beside `verify_provider_keys`, mirroring its proven structure — catalog-driven root resolution (`d.base_url` → `config.models.fallback_base_url` when `smoke_prefers_fallback_base_url` → `catalog.base_url` → `catalog.smoke_url`), `_LEGACY_ENV_VARS` inclusion (env-only zai still lists), injectable transport for tests (GET, no body — the `payload is None` branch), per-provider result `{'configured', 'ok', 'status', 'detail', 'models'}`. OpenAI-compatible only: `GET {root}/models`, parse the `{'data': [{'id': …}]}` shape (Ollama's `/v1/models` shim returns it too), ids sorted; native providers (anthropic/google — no catalog endpoint) report `ok None, models []` with the not-listed reason (Q4: free-text stays); `needs_key=False` (ollama) fetches without an Authorization header; no key + needs_key → `configured False`, no request. Read-only: no config writes, no secrets echoed (transport-level detail strings are truncated like smoke's). Endpoint `GET /config/provider-models` beside `/config/verify` (same `{'providers': …}` envelope). Frontend: new `frontend/src/lineup.ts` (removed), pure `lineupSuggestions(cfg, fetched)` — `fetched null` → today's bare prefixes (byte-compat default); fetched → one `provider:model-id` option per listed model, bare prefix retained for failed/empty/native providers, sorted and deduped. `ModelsConfig` section 2 gains a "fetch model list" button (fetching/error/fetched state, terse per-provider status line) feeding the existing `provider-model-suggest` datalist; `CfgTextField` gains an optional `list` prop so non-model fields (fallback_base_url) stop receiving model suggestions. Impact audited: composer `/models` and `models_payload` untouched; engine untouched; the endpoint is additive; `/config/models` PUT path untouched. Tests: backend in tests/test_config_api.py (injected transports, secret-leak probe on the raw response), frontend lineup.test.ts (pure function).

R87 (#323-#327) - wireframes v2: proportions, widget sketches, flow map, artifact chat card. Live-use verdict on the first real pack (operator: "a kid with a crayon could have done better") grounded four defects in the shipped R85 renderer: no proportions (grid auto-sizing made every column content-width), widget vocab rendered as text tags instead of drawings, notes crammed inline, and a minimal flow map; plus the #189 bug class repeating - emitted wireframes/html had zero chat presence. Backend unchanged (artifacts.py `_validate_wireframe` passes extra fields through, verified before design). Seam: wireframes.ts adds optional per-screen `columns`/`rows` weight lists (tolerant parse: present-but-invalid dropped with a problems entry, absent stays absent via conditional spread so old packs keep byte-identical shape) and `screenTracks()` mapping authored weights onto the template's own track counts as fr tracks (wrong length or bad values degrade to an equal split with a reported problem; absent is the silent v1 path). WireframeView v2: fixed 16:10 canvas per templated screen with a title bar, `Sketch` glyph per widget kind (nav/list/text bars, indented code lines, chart polyline, form fields+button, crossed image box, ruled table grid, action/tab pills, header band, placeholder hatch; unknown kinds get an honest generic box), notes moved to the region title attribute, flow map moved below the canvases. WireframeFlowMap v2: nodes carry title + region count (`data-map-regions`), trigger/label moved into hover `<title>` (negative test pins no visible text spam), arrowhead contract pinned. Chat surfacing: `emittedArtifacts()` (pending html+wireframe, cap 3) feeds a read-only `EmittedArtifactCard` (title, kind, View, dismiss) whose View goes through `requestArtifactFocus` - a module-level bus in artifacts.ts that records the id AND dispatches `cd-focus-artifact`; the shell (always mounted) activates the Artifacts panel on the event, while the panel consumes the bus at mount, so a View click on a CLOSED panel still scrolls to and rings the artifact (evaluator-caught race on attempt #148: a bare event dies while the panel mounts - fixed, real dispatch + jsdom open/closed-panel ring/scroll tests added, jsdom added as a dev dep for them). Docs: wireframes skill gains the proportions authoring rule (rule 5 + mistakes-table row) and columns/rows DSL reference; manual updated (proportions, sketches, hover notes, map-below, worked example carries columns/rows). Gates: vitest 277 passed (28 files), eslint rc=0, vite build ok (26.22s); scoped wireframes 47 + artifacts 16. Visual gate (webapp-testing, live server, evidence .scratch/wf_gate_*.png, inspected via vision): chat card renders, View click focuses + rings the artifact in the opened Artifacts panel, computed `grid-template-columns` on the live canvas = 110.078/137.594/302.719/137.609 px (exactly 16/20/44/20 of 692), aspect-ratio 16/10, 13 sketch glyphs, flow map legible (two titled nodes, region counts, arrowhead). Demo pack re-emitted with proportions (artifact nCQDeLPtero); frontend is dist-served, so a hard refresh shows v2 without a bounce. Two evaluator NEEDS_WORK rounds were taken and fixed (placeholder-vocab omission + under-covered glyph map on #324; the closed-panel focus race + missing dispatch/scroll tests on #326) - both re-released PASS.

#328 (R87) - View deep-link buried the editor: `cd-focus-artifact` -> `showPanel('artifacts')` -> `runCommand('show:artifacts')` docked with `direction: 'within'` against the active panel, merging Artifacts into the editor's tab group (EditorArtifacts strip, editor buried); the debounced layout save persisted the merge, so refresh only restored the screen if it beat the save. Root cause was the placement policy, not the R87 focus bus (the #326 plumbing worked exactly as built). Fix at the single chokepoint every entry shares (nav, palette, chat View bus): the `show:` branch in `workspace/commands.ts` - Artifacts docks as its own group BELOW the editor (editor-preferred reference guarded by grid location; closed/floating editor falls back to any grid-resident panel), every other panel keeps the historic dock-within-active placement (existing `show:trace` test passes unmodified). The loop guard was re-grounded twice against observed geometry: its centre-pixel heuristic encoded the old geography (with editor/artifacts split 50/50 the exact screen centre legitimately lands in the artifacts strip), so RED-2 now asserts visibility + anti-merge (editor stays visible in its OWN group; a group whose tab set mixes Editor and Artifacts is the bug), and RED-3 exempts the editor group's own wide strip (the merged-strip symptom carries concatenated labels like "EditorArtifacts"). Discrimination proven both layers: unit RED on the old code (3 failed, received `within`+active), loop fired RED-2 during diagnosis on the pre-fix dist. Gates: vitest 280 passed (28 files), eslint rc=0, vite build ok; layout loop OK on the live server with rebuilt dist (geometry probe: editor 752x267 own group with active tab, Artifacts 752x267 own group below, diff reflowed under it, chat/nav/explorer untouched).

#329+#330 (R87) - renderer swap: the hand-rolled Sketch glyphs are replaced by compiled Wireloom SVGs (operator verdict on v2: "ugly"; research doc + same-source spike picked Wireloom — MIT, 0 deps, deterministic, sketch-fidelity). Frontend-compile design (tech design #4): the `emit_wireframe` pack JSON stays the tool contract and the backend is untouched; `wireloom-adapter.ts` compiles each parsed screen to `.wireloom` source per screen — 12-widget mapping (header -> bold large text since wireloom `header` is window chrome only, nav/list -> slot rows, form -> inputs+primary button, table -> 2x3 `grid cols=2` cell grid — 3-col read as clipped at the window border in the visual gate and was narrowed, chart/image bare leaves, actions -> `row justify=end` pills, tabs, code -> muted dot lines, text -> eyebrow + notes line or placeholder dots — the label is never repeated as body text after the gate flagged duplication, placeholder/unknown -> slot), template rows -> `row:` bands with regions placed by their grid-areas rectangle, authored `columns` weights -> proportional `col <px>` against a 720px basis with the last column `fill` (wireloom's `ColWidth` is px|fill by construction — fr is not expressible; canvas shrink-wraps, verified by width probes), `rows` weights carried but vertical distribution is the renderer's, region `notes` -> wireloom `annotation` window-siblings targeting `id=`-tagged sections (`\n` kept as wireloom's escape; quotes/backslashes sanitized). `compileScreen` is total (never throws — the #314 tolerant-parse contract holds at the render seam); `renderPackScreens` is the async pack seam (per-screen svgs + problem lines, `isStale` guard so a re-emitted pack's late resolve is discarded, per-artifact id base so mounted packs cannot collide on svg ids). Grammar/API facts were probed against the installed 0.7.0, not assumed: render is async, bare containers take no colon, `annotation` is a window sibling, `avatar` needs initials, canvas width shrink-wraps. WireframeView v3: one async render effect + one state above the `vm.ok` bail (#320 hook invariant extended, static test now matches the JSX-returning bail so the scroll effect's inner guard is not miscounted), SVG injected via `dangerouslySetInnerHTML` (safe: wireloom escapes; our own compiled source) and letterboxed in the 16:10 frame, SSR shell carries a `data-wireloom-pending` placeholder until the SVG lands; flow map/focus/inline-edit/implement untouched. `screenTracks` removed (superseded by the adapter's width heuristic — single source of truth for weights); wireloom pinned exact 0.7.0, dynamically imported so it ships as its own lazy chunk (dist: wireloom grammar code isolated in index-Bi11cfgI.js, 29.01 kB gz; main chunk index-Brr2tdew.js without it). Gates: vitest 304 passed (29 files; adapter 27 — per-widget mapping, weights, bands, annotations, totality sweep, mocked async seam — view smoke updated to the v3 shell contract), eslint rc=0, build ok, claim_check rc=0. Visual gate (evidence .scratch/wf_gate_v3_gallery.mjs + wf_gate_v3_shot.py + wf_gate_v3.png, inspected via vision): verdict PASS — "reads as genuine wireframes, not flat placeholder boxes... unambiguously yes" on widget variety, dark-theme hierarchy, annotations with clean leader lines; first round flagged two defects (dashboard 3-col table grid flush/clipped at the right frame edge; text regions duplicating their label as eyebrow+body) — both fixed and re-inspected: clipping resolved (~90px clear margin), duplication gone, no new defects. Docs: manual wireframes.md renderer claims updated (compiled Wireloom drawing, notes as annotation callouts, dark theme); wireframes skill gains a "How packs render" section and the columns/rows reference is corrected (columns honored proportionally, rows carried — was "fr tracks"); RESCUE.md App.jsx count corrected 719->723 (`3df4f9d` net +4 — the parked R87 wave's drift, latent because local gates do not run the living-docs scan, caught by tests/test_claim_check before this push). Evaluator NEEDS_WORK on #330 twice, both fixed and re-released PASS: round 1 (gate evidence not in the repo + skill renderer note missing) — fixed by this entry, the .scratch gate artifacts, and the skill edits; round 2 (the design's "wireframes.test.ts untouched-green" gate was violated by in-place edits) — fixed by moving every v3-contract block (first-smoke internals, the v2 glyph describe, the hooks invariant with its bail matcher tightened to the JSX-returning bail) into `wireframe-view-v3.test.tsx` and restoring wireframes.test.ts to deletions-only (verified: the diff vs 444938e adds exactly two mover comments, zero assertion changes; 304 tests / 30 files green), with tech design #4 amended to record why the original gate was unachievable as written. Frontend is dist-served: hard refresh shows v3; no backend change, no bounce needed.

## R88 — View deep-link placement + dock-wrapper scroll belt (#331)

User bug on their exact saved layout: clicking a wireframe card's View with the Artifacts panel CLOSED made the screen unusable — a "little flat piece with no controls", content strip at top and black void below; refresh fixed it. Two stacked defects, both proven live in a fresh headless browser (bundle v0.4.0+3404829, server 2c180d4, the user's 1920 layout replayed verbatim): (1) the `show:artifacts` no-editor fallback took `anyGridPanel`, whose first hit is `nav` by panel-creation order, so Artifacts docked as a ~305px band inside the sidebar column; (2) after `addPanel` + `setActive` the dock wrapper — `min-h-0 flex-1 overflow-hidden` — was still *programmatically* scrollable (scrollHeight ~1752 because parked `renderer: 'always'` overlays inflate it), so focus auto-scroll slid the grid 475px up and left the void. The OPEN path (Artifacts already a tab) was benign in the probe: `setActive` only, geometry unchanged — which is why the bug only reproduced for the user when the panel was closed.

Design: one chokepoint, the `show:` branch of `runCommand` (`frontend/src/workspace/commands.ts`). The artifacts policy is now a named pure function `artifactsPlacement(openIds, inGrid) -> {reference, direction}` — editor in grid → its own group `below` (the #328 rule, mirrors diff-below-editor); else chat in grid → `within` the chat group as a tab (its historic home); else any grid panel EXCEPT nav; nav-only → no position (dockview seeds the first group). `below` stays reserved for the editor: splitting a fallback group's height would recreate exactly the cramped band. Every other panel keeps the historic dock-within-active rule. Extraction was behaviour-preserving on purpose — the `show:` reference assignment had grown into a four-branch nested ternary with `artifacts` tested twice, so the casing is gone and the shapes live in one named place, pinned by the same five command-level tests as before. Belt: the dock wrapper in `Workspace.jsx` moved `overflow-hidden` → `overflow-clip`, which cannot be scrolled even programmatically, so no future overlay inflation can shift the grid. Impact: no API, no store, no schema change; `workspace/commands.ts` is imported by the palette, nav and chat-card View paths only, all of which route through the same branch.

Verification seam: the #331 probe is a live Playwright walk because both defects are computed-layout facts that no unit test can reach — it seeds the user's exact 1920 layout, closes Artifacts, clicks View, then asserts wrapper `overflow == 'clip'` and `scrollTop == 0`, Artifacts group `x >= 300 && width > 900` (center column, not a sidebar band), every group `y >= 0` with the grid still reaching y >= 850, `documentElement` scroll == viewport, and no artifacts-only leaf in the debounced save. It began as `tools/view_layout_loop.py` (removed) and the R88 review folded it into `tools/ui_smoke.py` as `_view_layout` + a pure `_view_layout_failures()`: the same gate that already owns the dock probes (R64 sidebar click, R65 sash drag, R231 banner 5xx) now owns this one, so it can fail a verdict instead of a side script nobody runs. Report key `view_layout` follows the established exemption: absent = the step could not run (no emitted artifact card in this session), present-without-`ok` = defect. Waits are `wait_for_function` predicates, not sleeps (R231: a fixed wait photographs whichever state the machine reached), and the View click is DOM-dispatched because Playwright's mouse click reports "outside of the viewport" against dockview's parked overlay geometry — documented in the probe, it proves the command path rather than pointer hit-testing. Plan-step bookkeeping: `#331` closed in the squash commit `7634c0d` (PR #217; the per-fix pre-squash refs were rewritten away by that merge and every doc citation of them repointed here) before the review; this entry's own commit is the review-fix follow-up.

Review fixes ridden here (#332, two-axis review of `3df4f9d..7634c0d` — the reviewed pre-squash range rewritten away by that same squash): ROADMAP R87/R88 gain the AGENTS.md `**Audience:** human` line; R88's heading separator is an **em-dash** — the ASCII hyphen I first used made `parse_roadmap_md` (whose `_MD_ITEM_RE` requires ` - ` with U+2014) silently skip the item, so the planning store could not see R88 and `create_ticket` refused it (latent trap: a hand-written roadmap entry with an ASCII hyphen is invisible to every planning tool); fixed sleeps replaced by predicates; `artifactsPlacement()` extracted; duplicated R88 rationale reduced to one pointer in the test; unguarded `querySelector(...).click()` now returns a labelled reason instead of an in-page TypeError.

## R89 — nav is never a `show:` placement reference (#334)

The #331 fix covered Artifacts only; its review flagged that every other panel family kept the identical defect, filed as #334. In `runCommand`'s `show:` branch the non-artifacts placement was `{ reference: inGrid(activeId) ? activeId : anyGridPanel }` where `anyGridPanel = openIds.find(inGrid)` — `openIds` is panel-creation order and `nav` is first in the catalogue — so with the active panel floating or popped out (its group not `grid`), the new panel docked `within` nav's group: a tab strip inside the ~256px sidebar column, the exact band shape #331 fixed for Artifacts. A second shape existed when nav itself was the active panel (palette opened after clicking in the sidebar): `inGrid(activeId)` is true for nav, so the panel docked into the sidebar column even with everything else grid-resident, and the debounced save persisted it. The R59 P4 test "shows into the grid when the active panel is popped out" had pinned the buggy contract (`referencePanel: nav`) — written when "fall back to the grid" meant "nav is the only guaranteed grid panel", which stopped being true the moment other panels could sit in the grid while the active one did not.

Design: one rule, one source of truth — nav is never a placement reference, in either position. The non-nav scan already existed verbatim as `artifactsPlacement`'s terminal fallback, so it is extracted as `firstNonNavGridPanel(openIds, inGrid)` and reused by both. The general branch becomes: active panel referenced only when it is grid-resident AND not nav; otherwise the shared non-nav scan; direction stays `within` (the historic dock-within-active semantics — only the reference changes). When nav is the only grid-resident panel, the scan returns undefined and the position is omitted, so dockview seeds a fresh full-width group instead of docking into the sidebar. `show:nav` itself (degenerate: reopening a closed sidebar, so nav is never in `openIds`) routes through the same rule: it docks `within` the first non-nav grid panel — as a tab of the editor's group when the editor is grid-resident — and only omits the position (seeding a fresh group) when nothing non-nav is grid-resident. `Workspace.showPanel`'s editor pre-activation becomes a redundant safety net rather than the only guard for sidebar clicks.

Verification seam: `runCommand`'s existing fake-api seam in `commands.test.ts` — the R59 P4 test is rewritten to the corrected contract (active popped out, chat grid-resident → references chat, not nav), plus three new tests: floating active with a non-nav grid panel present → references chat (the spec's literal scenario), nav-only-in-grid with a floating active panel → position omitted (the band-bug core), and active nav (grid-resident) → references editor. RED confirmed the rewritten P4 test and the two #334 pins on the old code (each received `referencePanel:"nav"` or a nav reference where the contract forbids it); GREEN 26/26 in the file. Not re-probed live: the #331 `_view_layout` gate step is Artifacts-specific and still passes unmodified (the artifacts policy is untouched), and no gate step exists for a non-artifacts `show:` with a floating active panel — the band-shape physics (docking `within` nav = a narrow column) was already proven live by the #331 probe, and this change is the same mechanism under the same chokepoint. Recording that as the honest limit rather than extending the gate here. Gates: vitest 314 passed (30 files), eslint rc=0, `vite build` ok. Impact: frontend-only, single module + its test; callers (`CommandPalette`, `Workspace.showPanel`, the `cd-open-file`/`cd-focus-artifact` buses) all route through the same branch, no API or store change.

Pre-push review (2026-11-13, two-axis delegates over `origin/main...2f35e94`, run before push — the ticket-loop standard the post-push hook was standing in for): Spec found two real items, both fixed in-commit — the `show:nav` sentence above overclaimed (it merges into the editor's group whenever a non-nav grid panel exists; a fresh group happens only in the nav-only case), and the spec's literal scenario was pinned only via the popout flavor of the same code path, so the fourth test asserts the floating-active case verbatim (green-by-design: it pins already-correct behavior, coverage not a defect). Standards: no hard violations against CONTRIBUTING.md (which does exist at the root — prior sessions' "no CODING_STANDARDS/CONTRIBUTING" continuity notes were wrong; the brace-glob that "proved" it silently matched nothing); judgement-call nits recorded, not acted on: the nav-never rule lives at two adjacent sites (ternary guard + helper body), the getPanel-override boilerplate is now in six tests (a `withPanelLocation` helper candidate), the `getPanel(id)?.group.api.location.type` message chain (pre-existing in `commandList`), and the `(openIds, inGrid)` parameter clump.

#335 (R90) — review-path reviewer gets repo access. Diagnosis (probe `.scratch/probe_reviewer_tools.py`, red): `planning._review_impl` constructed `Agent(model=review_model, model_settings=settings)` — no toolsets, no instructions — so the reviewer received PLAN + directives[:2000] + diff[:8000] as pure text while those very directives demand "read the target area first" / "never guess APIs" / "evidence before done"; the engine's own error under a read attempt was `"Unknown tool name: 'read_file'. No tools available."`, and the reviewer's only honest move was the recurring remote complaint ("I don't have the repository in this session… ready-to-apply change set"). Git history confirms no update ever fixed it — the review path's only patches were the cp1252 crash and thinking forwarding. Fix mirrors the evaluator seam (#296): `toolsets=[build_toolset(Path(workdir), read_only=True)]` (glob/grep/list_dir/read_file bound to the session workdir), `instructions=load_prompt('review')` — the reviewer persona already existed in `prompts/review.md` but was only ever shown in the Standards panel (`server.py /sessions/{id}/standards`), never wired into the reviewer; its "run codegraph impact analysis" sentence was unfulfillable for this toolset (build_toolset grants no codegraph tools) and was reworded to "read the surrounding code of every symbol the diff touches (its callers and callees)" so instructions match granted tools; plus `UsageLimits(request_limit=8)` bounding the read loop inside the 300s ModelSettings timeout (same pattern as the evaluator pass). One chokepoint covers all three callers: UI Run review (`engine.review`→`review_diff_findings`), `worker --review`, and the plan-completion auto review (`update_step`→`_run_review`, whose findings steer the main agent). Test seam: `tests/test_review_seam.py` — a FunctionModel that emits a `read_file` tool call then reports the file content; the assertion is that the content appears in `engine.review`'s findings. RED (no tools → swallowed exception → "CLEAN — no findings") → GREEN 5/5. Gates: pytest 1197 passed/1 skipped, ruff clean, mypy clean (79 files). Honest limits, pre-existing and out of scope: the diff is still silently truncated at 8000 chars and any reviewer exception still returns `''` (surfaced as "CLEAN — no findings").

#336 (R90) — ask_user payload validation + AskUserCard crash containment. Root cause (trace-proven, two payloads in `~/.codingdude/traces/`): `ask_user` takes one opaque JSON `str` (pydantic cannot see inside it), `json.loads` admitted any shape, the worker broadcast it verbatim, and `AskUserCard` rendered option objects (`{"multi": false}`) in JSX child position → React #31 killed the whole workspace (the only boundary wrapped `<App/>`); the second run also dead-parked (card unanswerable, no ASK_USER_RESOLVED, 1800s timeout, work lost). Three layers: (1) tool boundary — new `_normalized_questions` in `tools.py`: non-empty array of objects, non-empty `question` str, `options` list[str], `multi` bool; ModelRetry messages name the concrete fix (`"multi" is a flag on the question itself, not an option`) so the model resends with labels intact — the labels were genuinely absent in both traces, so coercion would have shipped four blank options; the asker and the QA recorder now see normalized defaults (`{'question', 'options': [], 'multi': False}`). (2) frontend pure seam — `normalizeAskQuestions` in `askUser.ts`: non-array → [], drops entries without a usable question string, maps every option to a string (`'(unlabelled option)'` otherwise), `multi === true`; tested verbatim against both trace payloads in `askUser.test.ts`. (3) containment — `ErrorBoundary` gains a `fallback` prop; chatCards' new `CardBoundary` wraps `AskUserCard` + `PendingArtifactCard` (bodies renamed `*Body`, exports preserved so `Chat.jsx`/`Workspace.jsx` call sites are unchanged); `AskUserCard` renders from normalized questions with `${i}:${o}` keys (bare object keys were also duplicate-key bait). Evidence: server RED 5 failed (no validation) → GREEN, `tests/test_ask_user.py` 10 passed including defaults-normalized-before-asking; frontend RED 4 failed (function absent) → 10/10 in the file; full gates vitest 318 passed (30 files), eslint rc=0, vite build ✓ (29.75s). Impact: worker broadcast and `Artifacts.jsx` QA history render paths unchanged — they now receive validated/normalized data upstream; `Artifacts.jsx` still renders persisted questions raw, acceptable because new entries are boundary-validated (noted, not fixed).

## #337/R91 — upstream per-request compaction + prompt caching (local adoption)

**Problem:** compaction ran only at run start (`HistoryManager.maybe_compact`, one caller: `engine._prepare_history`); the mid-run tool loop grew requests unbounded until providers 400'd (deepseek-flash "maximum context length… 1,213,083 tokens" incident). The estimator undercounted what the wire carries (`ToolCallPart.args` counted as 0; `BinaryContent` repr-stringified ~2000×; CJK ~2× under). Separately, no prompt caching was enabled — every request re-paid full price for the static prefix (base instructions + directives + skills index + tool catalog).

**Upstream API (verified against installed pydantic-ai 2.66.0 source, not docs):**
- `Agent.__init__` accepts `capabilities=[...]` (core; no harness package was installed at R91 time — R93-B added one for ToolOutputLimits/WarnOnCacheBusts only).
- `pydantic_ai.capabilities.ProcessHistory(processor)` implements `before_model_request`; its output is written to the outbound request (`request_context.messages`) AND the persistent run history (`ctx.messages[:] = messages`, in-place) — edits persist mid-run. Processor contract: sync/async, `(messages) -> messages` or `(ctx, messages) -> messages` (modules `pydantic_ai._history_processor` and `pydantic_ai.capabilities.process_history`, read from `.venv`).
- `pydantic_ai.capabilities.Caching(retention=True, messages=True)` contributes `ModelSettings(cache=True)` via `get_model_settings()`; provider profiles translate it (Anthropic explicit breakpoints; implicit-cache models no-op; provider-specific settings take precedence) (module `pydantic_ai.capabilities.caching`).
- Harness compaction classes (TieredCompaction etc.) were NOT in the installed package at R91 time — we compose `ProcessHistory` with our own mechanical pass. **Superseded by R93:** harness 0.68.0 is a dependency now and those classes exist; adopting them is a deliberate deferred decision, reasoned in `## R93` below.

**Design:**
- `context.py`:
  - `message_tokens` counts what the wire carries: `tool-call` parts → `str(part.args)`; `BinaryContent` → flat `IMAGE_TOKENS = 1600`; non-ASCII chars at 2 chars/token (documented approximation; provider-reported truth still lands via `persist_actual_context`).
  - New pure `mechanical_compact(messages, cm, *, keep_budget_fraction=0.5, max_part_chars=8000) -> tuple[list, int]`: only meaningful when `cm.usage(...).needs_compaction`; a token-budget walk newest→oldest keeps messages until the budget (fraction of the model limit) is spent; tool-returns past the budget are stubbed (`CLEARED_STUB`) and oversized ones truncated; **parts are never dropped** (tool-call/result pairing survives pydantic-ai history validation); user-prompt parts stay verbatim. No LLM call in the request path — the LLM summarizer stays run-start-only (`maybe_compact`).
  - Design correction found by the end-to-end test: a message-count keep window is wrong — pydantic-ai merges consecutive user turns when it normalizes history in-run, so 5 oversized returns can sit inside the newest 10 *messages*. Size, not count, is what reclaims context; hence the budget walk.
- `run_pipeline.py`:
  - `PromptAssembler.agent(..., capabilities=())` → `Agent(capabilities=list(capabilities))` when non-empty (the single construction chokepoint).
- `engine.py` (`_assemble_agent`): builds the capability list from config — `ProcessHistory(processor)` where `processor(messages)` = fail-open guard (exception → log + return unchanged; compaction must never kill a run) around `mechanical_compact` gated by `cm.usage(...).needs_compaction`, emitting a `CONTEXT_COMPACTED` trace dict (before/after tokens, cleared count — consistent with the plain-dict `CONTEXT_USAGE` event); plus `Caching()` when `models.prompt_cache`.
- `config.py` (`ModelLineup`): `compact_per_request: bool = True`, `prompt_cache: bool = True` (both commented in the generated default template).

**Confirmed impact (read, not assumed):**
- Persistence: `engine._run_agent` persists `run.all_messages()` after every tool turn (H7); since `ProcessHistory` mutates pydantic-ai's run message list in-place, compacted history persists automatically — no new persistence code.
- Downstream of estimator change: `CONTEXT_USAGE` events, run-start `maybe_compact` trigger, `persist_actual_context` fallback estimate, UI context meter — all become more honest; `usage_percent` may rise for image/args-heavy histories (expected; the estimate crossing the trigger earlier is the point).
- `plan_compaction` (importance sets) untouched — still the run-start summarizer's policy. Size-blind retention of high-importance messages remains possible at run start (known gap, not widened by this change).
- Trace/UI: new `CONTEXT_COMPACTED` event type; no schema change to existing events. `traced` forwards every event to `emit`, so the UI stream carries it like `CONTEXT_USAGE`.

**Engine-level seam (`tests/test_engine_context_guard.py`):** mid-run growth through a REAL `read_file` of a 48k-char file at `context_limit=6000`: request 2 goes out with the oversized return truncated to the cap (+marker), `CONTEXT_COMPACTED` in the emit stream, and the persisted session history carries the truncation; with `compact_per_request=false` request 2 receives the full 48k payload and no compaction event. Truncation precedence note: a part that is BOTH oversized and past the budget is truncated (not stubbed) — the newest content head is worth keeping; stubbing applies to budget-exhausted parts within the size cap. `sanitize_history` note for test authors: a seeded history ENDING in a tool-return is treated as a crashed run and trimmed on load — seed histories must end in a user turn.

**Tests (seams pre-agreed in #337):** `tests/test_context.py` (estimator additions, `mechanical_compact` behavior incl. pairing preservation); `tests/test_context_capabilities.py` (processor closure: over-limit compacts + emits event, under-limit identity, exception fail-open; `Caching().get_model_settings()`; `PromptAssembler.agent` forwards capabilities to the Agent; end-to-end FunctionModel run proving stubbed returns leave the wire); `tests/test_engine_context_guard.py` (engine assembly + flag gating, mid-run growth, persistence).

**Review round (two-axis code review, post-implementation) — deltas:**
- **Fix-loop inheritance** (spec-axis finding): the fix loop's retry agent (`engine._run_fix_loop`) takes the same capability list via `AgentSpec.capabilities`; its `message_history` is the grown main-run history, so an unguarded retry re-shipped the over-limit payload. Construction spy + payload twins pin it (`test_fix_loop_retry_agent_carries_capabilities`): retries=1 agent carries `ProcessHistory` iff `compact_per_request`; the retry request's big return is ≤ cap under the gate, full 48k without it. The claims/post-run retries run as fresh Engine runs, so they go through `_assemble_agent` and are guarded by construction.
- **Guard semantics** (both axes): every firing emits `CONTEXT_COMPACTED` — `cleared=0` still reports, because silence would hide a history drifting toward the provider 400; a firing that leaves the estimate over limit logs `per-request compaction insufficient` (bulk outside tool returns — giant `ToolCallPart.args`, user/assistant text — is deliberately not reclaimed: mutating args breaks replay, and user text is the run's ground truth). Exception wording is `guard error` (the emitter can raise too, not just the estimator).
- **`context_capabilities` hoisted** into `run_pipeline` (next to `PromptAssembler.agent`, the construction chokepoint) with a typed signature (`cm: ContextManager`, `traced: Callable[[dict], None] | None`); engine passes the two config flags; `engine.py` imports it top-level alongside its `run_pipeline` siblings.
- **Cache settings recording** (spec item 3): `Caching().get_model_settings() == {'cache': True}` verified on installed 2.66.0 source and pinned by test. The unified `cache=True` is what we emit on every provider; per-provider translation happens profile-side (Anthropic → explicit breakpoints, OpenAI → prompt-cache options, implicit-cache providers — the local deepseek/GLM lineup → reads as ordinary tokens, i.e. a no-op) per pydantic.ai capabilities/caching docs. We emit no per-provider settings ourselves; recorded here rather than fabricated.
- **Known tradeoff (accepted, docs-sourced):** a compaction rewrites the history prefix, so that one request's cached prefix is invalidated (upstream lists history-rewriting processors as cache busters). Compaction is rare (0.80 threshold); caching pays on every other request — net positive. `max_part_chars` truncation applying at ANY age is deliberate: without it a single oversized fresh tool return inside the keep window still 400s — the exact incident shape.

**Gates (this review round):** `uv run pytest -q` 1216 passed / 1 skipped (the new fix-loop capabilities test included), `uv run ruff check src tests` clean, `uv run mypy` clean (79 source files; `PreparedRun.cm` honestly typed `ContextManager` in the process).

## #338/R91 — prompt caching for general LLM use (capability adoption + config surface)

**Problem:** #337 shipped caching for the main run agent only, as one hardcoded boolean — correct for our GLM/DeepSeek lineup (both cache implicitly, the setting is a no-op) but not for an open-source project that must be right on Anthropic, Bedrock, OpenRouter and OpenAI. Three defects, all in our source:
1. **Adoption:** eight `Agent(...)` constructions carried no capabilities — summarizer, memory extractor, claims auditor, **claims retry**, evaluator, reviewer, delegate, vision. The retry was live risk, not merely missing value: it replays `(history or []) + result.new_messages()` — the entire grown run history — so it re-shipped the exact over-limit payload #337's guard exists to stop, with no guard and no cache.
2. **Surface:** `Caching` exposes `retention: bool | '5m'|'30m'|'1h'|'12h'` and `messages: bool`; we set neither. Our own `ask_user` timeout is 1800 s — six times Anthropic's 5-minute tier — so a provider-default cache expires at every ask and the next request re-writes the whole prefix at 1.25x. And every one-shot agent was caching a conversation no later request reads: a 1.25x write for nothing.
3. **Provider knobs:** `bedrock_cache_*`, `anthropic_cache*`, `openrouter_cache_*`, `openai_prompt_cache_options` / `openai_prompt_cache_retention` were inexpressible, and per the `ModelSettings` cache docs (pydantic-ai 2.66.0) any of them **supersedes** the unified `cache` field for its provider.

**Upstream facts (verified against installed 2.66.0 source, not docs):**
- `Caching.get_model_settings()` short-circuits: `messages=True` (or `retention is False`) → `ModelSettings(cache=<retention>)`; otherwise → `CacheConfig(retention=..., messages=False)`. So a tier with `messages=True` is a bare `cache='1h'` string, and the one-shot form is an explicit config dict (module `pydantic_ai.capabilities.caching`).
- `snap_cache_retention` degrades an unsupported tier to the nearest *shorter* supported one; a provider with no tiers keeps its own default. This is why a single global tier is safe per provider — no per-model override map needed.
- Capabilities contribute per-request model settings: the combined capability (`pydantic_ai.capabilities.combined`) merges `get_model_settings()` on top of the agent's own, last-wins. That is what lets provider passthrough reach every agent without a settings merge at each call site.
- `Agent(capabilities=[])` is byte-identical to omitting the kwarg (verified: `_cap_model_settings is None`, run succeeds) — so every site passes `capabilities=` unconditionally and needs no conditional-kwargs dance.

**Design:**
- **New `codingdude.agent_caps`** — the single resolution point (deep module, no config import; takes any object exposing the three fields):
  - `parse_cache_retention` / `validate_cache_settings`: fail-fast validation, used by BOTH config paths (raw `config.toml` load and the `PUT /config/models` boundary), so a bad tier or typo'd provider key cannot reach the request path where pydantic-ai would raise or silently ignore.
  - `PROVIDER_CACHE_SETTINGS`: the fourteen documented provider keys, mirrored so a typo is a load error instead of a no-op that looks configured.
  - `ProviderCacheSettings(AbstractCapability)` with `get_model_settings()` returning the passthrough dict — one capability, every agent, no per-site settings plumbing. Fixed `id` so `combine` keeps one per agent, like `Caching`.
  - `cache_capabilities(models, profile)`: `RUN` (conversation cached; honours `prompt_cache_messages`) vs `ONE_SHOT` (`messages=False`). `prompt_cache=false` disables library-managed caching but still honours an explicit provider map — separate intents, not one flag.
- **`config.py`:** `prompt_cache: CacheSpec = '1h'` (was `bool = True`), `prompt_cache_messages: bool = True`, `prompt_cache_settings: dict[str, object] = {}`; widened at all four parse/serialize sites (dataclass, `ModelLineupIn` + validators, `models_payload`, `apply_project_models`, raw toml parse) and documented in the generated template.
- **`run_pipeline.py`:** `context_capabilities(cm, traced, *, per_request, models)` now takes the resolved `[models]` config instead of two booleans and delegates caching to `cache_capabilities`; `one_shot_capabilities(services)` is the shared one-shot profile; `context_manager_for(services, model_name)` extracted from `HistoryManager.context_manager` so the claims retry gets the same limit the run used.
- **Claims retry** now carries `context_capabilities(...)` — guard *and* `RUN` cache (it re-reads the audit prompt over the whole history).

**Confirmed impact (read, not assumed):**
- Threading: the four plugin-built sites (vision, planning reviewer, evaluator, delegation) receive `models` from `PluginContext.config.models` at construction; `evaluate()`/`_review_impl`/`delegate`/`inspect_image` build the capability list where the Agent is constructed. `build_planning_toolset` → `_run_review` → `_review_impl` and `review_diff_findings` gained an optional `models=None`, so every existing caller/test keeps working (engine passes the real config).
- `PromptAssembler.agent` lost its `kwargs` dict and passes `capabilities=list(capabilities or [])` explicitly — one construction seam, no conditional keyword.
- No frontend change: `prompt_cache` was never rendered in the config UI, so the widen is backend-only.

**Invariant + tests:** `tests/test_agent_caps.py` pins resolution (tiers forwarded, both profiles, `messages` semantics), validation (bad tier, unknown provider key, and that every documented key is accepted), the passthrough reaching a real Agent (`_cap_model_settings` carries both `cache` and the provider key), the config surface end to end (toml parse, load-time rejection, boundary rejection, defaults), and an **AST adoption guard**: every `Agent(...)` in `src/codingdude/**` must pass `capabilities=` — the structural regression is agents added later, and only a source scan stays true for code nobody has written yet. `tests/test_context_capabilities.py`'s flag-gating test now uses stub `models` objects (the guard and caching are independent gates).

**Known limits (deliberately out of scope, next tickets):**
- No cache telemetry: `cache_read_tokens` / `cache_write_tokens` / `cache_hit_ratio` on the usage record are still unwritten, so "caching enabled" cannot yet be distinguished from "caching working" on a given provider — that is C.
- Translation is unverified locally: `pydantic_ai.models.anthropic` is not in this wheel, so Anthropic-native goes through Bedrock/OpenRouter here; tests prove we *emit* the right settings, not that a provider honours them.
- Our own compaction still rewrites the prefix wholesale when it fires (1.25x write on that request); graded/batched clearing is D.

**Gates:** `uv run pytest -q` 1252 passed / 1 skipped; `uv run ruff check src tests` clean; `uv run mypy` clean (80 source files).

## R92 #339 — pre-push review as a gate, not a convention

**Problem (verified in source, not inferred):** the mandated pre-push two-axis review (project notes #22/#25) had no enforcement point anywhere. `.git/hooks` is empty and `core.hooksPath` unset; `gates.bat` runs ruff/mypy/pytest only; `git_push` had exactly one precondition — user consent via `_gate`; and the only automated nudge was a string appended to the push *output*, so it fired after the irreversible act. The review seam itself was also broken: `_review_impl` ran `git diff HEAD`, which is empty immediately after a commit — exactly when a pre-push review runs — so a "review" of committed work reviewed nothing and returned CLEAN, and every exception was swallowed into an empty string, also CLEAN.

**Design — state, not prose:**
- **`codingdude.review_gate`** (new, stdlib-only): `collect_review_diff(workdir, base)` = `git diff BASE...HEAD` + `git diff HEAD`; `review_diff_key` = sha256 of it — content-addressed, so an amend or rebase that leaves the diff identical keeps a review valid, and one changed byte voids it; `record_review(...)` writes `<git-dir>/codingdude/review.json` and refuses when either axis's evidence is blank; `require_review(...)` raises `ReviewGateError` when no record matches the current key (unreadable record included — fails closed).
- **`tools.build_git_toolset`:** new `record_review` tool (ModelRetry on a blank axis — the evidence shape proven by #293); `git_push` calls `require_review` **before** `_gate`, so an unreviewed push never reaches the consent prompt.
- **`planning._review_impl`** reviews the branch through the same `collect_review_diff` (one definition of "the diff" for both reviewer and gate) and returns an explicit `REVIEW FAILED — … UNREVIEWED` string instead of an empty string on exception; the 8000-char cap now prints how much it withheld.

**Bypasses closed after the first review pass** (each one was a hole, none was hypothetical):
- *Caller-chosen range.* `record_review(base='HEAD')` made the committed range empty, so a record over `sha256('')` matched any commit. `resolve_base` now decides the range itself — merge-base with the default branch, or the empty tree for a branch with no remote ref yet — and the tool no longer takes a base.
- *The shell.* `shell("git push …")` reached the remote through the approval tier and knew nothing about the record. `_is_direct_git_push` refuses it and points at `git_push`.
- *The file tools.* `<git-dir>/codingdude/review.json` was writable through `write_file`, so a record could be fabricated. `build_toolset.resolve` now refuses any path inside `.git` — git state reads through the git tools.

**Confirmed impact (read, not assumed):** `_review_impl` is the single review body behind all three entry points — `engine.review_diff` (UI "Run review"), `worker --review`, and the plan-completion pass `_run_review` — so all three now review committed work, not just the work tree. `engine.review` surfaces the failure string rather than "CLEAN — no findings", closing the #266 false-clean path. `record_path` resolves `--absolute-git-dir`, so linked worktrees keep separate records. The post-push directive text stays (its tests pin the range wording) but is now labelled a failsafe.

**Known limits (stated, not implied):** the gate cannot verify the evidence — an agent can record a review it did not perform, the same accepted boundary as `update_execution_step`; the record is per-clone and last-write-wins; the longrun `pre`-authorized draft-PR path is exempt because its review cycle is a separate design; the shell guard is a regex over the command text, so a script invoked by name that pushes internally is not caught (closing that needs the sandbox/lane layer); and `gh pr create` plus the GitHub MCP file tools are not gated.

**Review budget, corrected after this seam failed R94's own pre-push gate.** The
reviewer pass carried a fixed 8-request cap, chosen so a tool-happy reviewer could
not spin inside its 300 s timeout. On a seventeen-file branch that cap refused
before the work: the reviewer ran out of requests without producing a verdict and
the gate reported the diff UNREVIEWED — the loud failure doing its job, but with
nothing behind it. The budget now follows what the pass must read
(`limits.review_request_limit`: floor 8, two requests per changed file, ceiling
120), and `review_gate.changed_file_count` derives the file count from the diff
headers so the two definitions cannot drift.

Two corrections followed, each caught by its own failure. The ceiling of 40
stopped the budget growing at sixteen files, so a wide branch was refused again
(#349: ceiling 120, one request per file plus the floor up to 56 files). Then
both review callers were priced from the diff alone, so the plan-completion pass
on a clean tree - where the diff is empty however much verification the plan
needs - got the empty-diff floor of 8 and died mid-verification (#353:
`planning._review_request_budget` is the one place a pass's budget is computed,
and it counts two requests per plan step, the same unit as a file, because a
plan review's work items are its steps).

## R93 — delegation budget integrity, harness capabilities, local-OTLP tracing (#340–#342)

**Problem (read in source, not inferred).** Three independent holes, found by checking our run path against pydantic-ai's multi-agent guide:

1. `tools.delegate` had no `RunContext` parameter at all, so it could not pass `usage=ctx.usage`: a delegated run's requests and tokens never reached the parent run's accounting or its `UsageLimits`. Its `UsageLimits(request_limit=cfg.max_requests)` was a fresh allowance *per delegation*, so the parent could never be bounded over a tree it could not see. Separately, `operator_files_toolset` wrapped only the main agent's toolsets (`engine._assemble_agent`), so `AGENT_STOP` was invisible for the whole of a delegated run.
2. A single oversized tool return entered history unbounded. Our own tools self-cap (shell 8k, exec 6k) but `read_file` caps at 256 KB (`tools.MAX_READ_BYTES`) — roughly 64k tokens in one call — and MCP toolsets (github, codegraph, chrome-devtools) return whatever the server sends, with no cap of ours at all.
3. Nothing was traced. `logfire` was present as a transitive dependency, `configure` was never called, and no `Agent` carried `name=`, so a failed run arrived as a provider error string and its composition had to be inferred from usage.

**Design.**

- **Delegation is a slice, not a reset** (`delegation.child_usage_limits`). The child shares the parent's accumulator (`sub_agent.run(..., usage=ctx.usage)`) — pydantic-ai mutates that `RunUsage` in place, verified — and its request cap is `min(parent.request_limit, used + [delegation].max_requests)`. A bare `request_limit=max_requests` would abort the *first* request of any session that had already spent more than that. Cost and token limits carry over unchanged, so a delegation that would breach the session's cost cap aborts exactly as the parent would.
- **The kill switch reaches inside a delegation.** The delegate's inner toolsets are wrapped in `operator_files_toolset` *outside* error feedback, and `OperatorHalt` joins `tool_errors._PASSTHROUGH`, so a halt observed mid-delegation escapes unconverted to `Engine`'s halted-outcome handler instead of being retried as a tool failure.
- **`ToolOutputLimits` + `WarnOnCacheBusts`** from `pydantic-ai-harness`, added in `run_pipeline._bounded_output_capabilities` at the existing RUN capability seam. Band: 80k chars → head/tail truncate to 40k, chosen between our own tool caps and `read_file`'s 256 KB: every ordinary source file stays fully readable, pathological returns are stopped where they are produced. Different layer from the `ProcessHistory` guard, which reclaims *history* at request time and cannot help with a return that is already over the window on arrival. `ToolOutputLimits.before_run` refuses to run without a workspace or store, so a `LocalFileStore` is passed as the precondition even though the band truncates rather than spills.
- **`tracing.configure_tracing`** (new module): logfire with `send_to_logfire=False` plus a batched OTLP exporter at `[telemetry] otlp_endpoint`. Off by default, idempotent, never raises — an absent collector degrades to no traces. Called once in `worker.run`, because workers execute runs and the server executes none.
- **Every `Agent` is named**; an AST guard in `tests/test_tracing.py` fails any future construction without `name=`.

**Confirmed impact (read, not assumed).** pydantic-ai omits the first `RunContext` parameter from the model-visible schema — pinned by test (properties exclude `ctx`, `required == ['task']`), so the delegation contract the model sees is unchanged. `context_capabilities` is the single capability seam behind the main loop, the fix-loop retry and the claims retry, so the output bound and cache-bust signal apply to all three. `build_delegation_toolset` is the only delegate constructor, so halt reach and usage sharing are uniform across the read-only and exec sub-toolsets. Tests that call `delegate.function(...)` directly now supply a synthetic run context, which made the `RunContext` contract explicit rather than implied.

**Decisions not taken (stated, not implied).**

- **No `CancellationToken` threading.** The guide recommends it for cancelling a tree, but this process has no in-process canceller: runs are torn down by asyncio task cancellation, which already propagates through the delegate's `await`, and `operator_files` is documented as poll-free with no watcher thread. Threading a token nothing can call `cancel()` on would be dead code; revisit when a real canceller exists.
- **Harness compaction not adopted.** `ClearToolResults`, `ClampOversizedMessages` and `TieredCompaction` were inspected by signature only: they occupy the same slot as `context.mechanical_compact` and map onto it (tool-return stubbing, `_replaced_part` head/tail truncation, the budget tier). The ticket's rule — adopt only if they cover tool-result clearing and a window-relative budget without losing the tool-call/result pairing — is a *necessary* condition, and reading signatures cannot establish the pairing half of it. Adopting means deleting a tested guard and re-proving the per-request path against a live history, which is its own change with its own RED/GREEN. Deliberately deferred, not rejected.
- **`SubAgents` not adopted.** Our delegate carries worktree isolation and a composed brief that the capability does not; the semantics worth borrowing (shared usage) were borrowed directly.

**Version note.** Harness 0.68.0 pins `pydantic-ai-slim==2.68.0`, so adoption forced 2.66 → 2.68. The full suite passed unchanged on 2.68 with no reconciliation — the 2.67/2.68 changes the research note flagged (`framing_announcement` default, `provider_settings` move) do not touch anything we use. Harness is 0.x and may break between minors; the pin is `>=0.68.0`.

**Environment note.** Verification ran in `.venv-harness` (`UV_PROJECT_ENVIRONMENT`) so the live `.venv` could not be half-updated under a running server — the failure mode recorded in RESCUE.md. The next `uv sync` is what moves the real environment.

**What the two-axis review of this change caught** (each was a real defect in the first version of the diff, not a hypothetical):

- *Double billing.* Sharing the accumulator makes `result.usage` the session's **cumulative** total, so billing it charged the whole session to each delegation — and the parent billed the same spend again on its own result. `tools._usage_delta` now bills the difference against a snapshot taken before the run, and the `DELEGATION_COMPLETED` event and the `[delegation].max_cost_usd` comparison use that delta too. Pinned by `test_delegation_bills_the_delta_not_the_session_total`.
- *A typo in the endpoint stopped the worker.* `validate_otlp_endpoint` raised out of `load_config`, which is the opposite of the contract ("never fail a run"). Load now logs and sets `enabled = False`. Related: `enabled = bool(value)` made `enabled = "false"` mean *true*; `config.coerce_bool` requires a real TOML boolean.
- *A stale claim left in this file.* R91's "harness compaction classes are NOT in the installed package" became false the moment the harness was installed; corrected in place with a pointer here.
- *`st_ctime_ns` is not creation time on POSIX.* The docstring said it was. Round two replaced the key entirely: `begin()` stamps a per-session `seq` (see below), because on POSIX a later capture into an older checkpoint bumps its `st_ctime` — so the timestamp could order it *after* a newer one. `list_checkpoints` and `rewind_to` still share one key, so the list cannot display an order the undo would not honour.
- *Duplicated operator boundary.* Both call sites wrote `[operator_files_toolset(t, workdir) for t in toolsets]` when the existing helper already accepts a list; both now pass the list.

**Second review round (pre-push, two independent axes).** The first round fixed the delegation side of the double count and left the parent side standing; these are the defects the second round found, each verified in source before changing anything:

- **Delegated spend was still counted twice.** Round one made the *delegation's* row a delta, but the run's own row is billed from `result.usage` — the same accumulator the delegation mutated — so every delegated request landed in two rows and `db.session_usage` (which sums the table, and which `check_budget` reads) counted it twice. The Budget Cap advertised as surviving `--yolo` would have halted at roughly half the real spend. Fix: `delegation.DelegatedSpend`, one ledger per run, created in `Engine.run`, threaded through `PluginContext`/`_assemble_agent` into the delegation toolset and subtracted at `_finalize_run`. The invariant is now explicit — **usage rows partition the spend**, so `SUM(rows)` is the true total whether or not the run's own row ever lands. RED proven end-to-end: with the ledger bypassed, `test_delegated_spend_is_billed_once_end_to_end` asserts `4 == 3` — parent 3 (one of them the delegation's) plus the delegation's own row.
- **`[telemetry] enabled` could still stop a worker.** Round one hardened the endpoint and left `coerce_bool` raising out of `load_config`, pinned by a test asserting the raise. Both are now the same rule: any malformed `[telemetry]` value logs once and leaves tracing off. The doc that said "anything else fails at load" said the opposite of "never fatal" two lines above it; both lines now state the one behaviour.
- **An aborted delegation billed and traced nothing.** `except UsageLimitExceeded: return` sat *before* the `_usage_delta`/`_bill`/`DELEGATION_COMPLETED` block — so the one path where spend is guaranteed recorded no cost and left `DELEGATION_STARTED` with no terminal event. The delta is now read off `ctx.usage` for that path too, and the event carries `aborted: true`.
- **The abort message could name a budget that had not fired.** `child_usage_limits` takes the min of the delegation slice and the session cap, so a tight `[models].request_limit` aborts a delegation while the text blamed `[delegation].max_requests`. It now reports whichever limit actually bound.
- **A missing harness killed every agent build.** `_bounded_output_capabilities` imported `pydantic_ai_harness` unguarded, at a seam whose sibling guard (`ProcessHistory`) is deliberately fail-open. It now degrades to `[]` with one warning: these are extra protections on top of the history guard, not the guard itself.
- **The adoption guards were blind to three of the four call forms.** `tests/test_tracing.py` and `tests/test_agent_caps.py` both matched on `node.func.id == 'Agent'`, so `pydantic_ai.Agent(...)`, `pai.Agent(...)` and `from pydantic_ai import Agent as A` would all have shipped unnamed and without capabilities — the exact drift the guards exist for. One matcher (`helpers.agent_call_nodes`, alias-aware) now serves both, a blank `name=''` counts as missing, and `test_the_agent_matcher_sees_every_construction_form` pins that it catches all four forms, so the guard cannot silently stop guarding.
- **Two weak tests.** `test_one_shot_agents_keep_prefix_caching_only` asserted a name was absent from a list that was empty for an unrelated reason (`prompt_cache = False` ⇒ `[]`); it now enables caching and asserts the positive half too. `metadata.version('pydantic-ai-harness') >= '0.68.0'` is a *string* comparison — `'0.100.0' >= '0.68.0'` is False, which would have failed the guard on the first legitimate 0.100 release.
- **`logfire` and the OTLP exporter were imported but not declared.** They resolved only through pydantic-ai → logfire → logfire-sdk. Both are now direct dependencies; `uv.lock` changed by four lines, no version churn.
- **A silent `except: pass` on the billing path.** It now logs with the session id: accounting must never fail a run, but it must not fail invisibly either.
- **The checkpoint tiebreak was a platform-dependent guess.** `_created_ns` returned `st_ctime_ns` and the docstring called it creation time. On POSIX it is inode-change time, and `capture_file` writes *into* the checkpoint directory, so an older checkpoint that receives a capture later carries a newer value — the ordering could invert, which is the #343 data-integrity defect in a new form. `begin()` now stamps a monotonic per-session `seq` and `_ordered_ids` sorts on `(created_at, seq, st_ctime_ns, name)`. This deviates from #343's stated mechanism deliberately: the ticket named `st_ctime_ns`, and `st_ctime_ns` cannot carry the guarantee on POSIX. Pre-`seq` checkpoints fall back to the old key, so existing timelines keep their order.
- **Two claims corrected rather than implemented.** #341 said the surfaces are "validated at both config paths like `[models]`"; `[telemetry]` is read only by the global `load_config` and a project `.codingdude.toml [telemetry]` is ignored — recorded here and in the manual as global-only, since one collector serving every project is the intended shape, not an oversight. And "logged once" was not true: `_configured` stays False after a failure (that is what lets a later fixed call succeed), so every run re-warned; a separate `_warned` flag now makes it once per process.



## R94 — run observability & spend governance (#345–#348)

Three follow-on gaps left by R93, plus a docs repair, shipped as one branch.

**Design.** Ownership of a spending cap was the open question, and the answer is
three scopes with three mechanisms, no overlap:

| Where | Scope | Mechanism |
|---|---|---|
| `[models] max_cost_usd` / `max_total_tokens` | one run | `UsageLimits`, checked by pydantic-ai before each request |
| `[delegation] max_cost_usd` / `max_requests` | one `delegate` call | a slice of the run's spend, same mechanism |
| `--budget` (Budget Cap) | whole session | the usage ledger (`db.session_usage`), across runs |

`src/codingdude/limits.py` is the single definition of the first. It is
deliberately not in `delegation.py`: nothing in it is delegation-specific, and
that module already owns brief mining, delegation budget arithmetic and span
naming. Its `request_limit=None` default is what preserves "an unconfigured
install behaves exactly as before" — a seam that never bounded requests does not
start doing so, and it returns `None` (the library default) rather than an
empty `UsageLimits` that might differ.

Delegation span naming is one helper, `delegation.delegate_span_name`, feeding
both `Agent(name=...)` and the `span` field of `DELEGATION_COMPLETED`, so the
trace and the event cannot drift into two vocabularies. Derived from the fixed
function registry, never task text: an unbounded value in a span name is
unbounded trace cardinality.

**Ceilings stated rather than glossed.** `cost_limit` is enforceable only where
pydantic-ai can price the model. Verified in 2.68.0: `check_before_request`
cannot fire when `usage.cost is None`, and `UsageLimits.check_cost` emits
`CostNotFoundWarning` to say so. `total_tokens_limit` needs no pricing, so it is
the ceiling that always holds. Both behaviours are pinned by tests, including
the warning's message.

**Defects found by the two-axis review, each verified in source before fixing:**

- **A configured ceiling vanished on any project override.** `apply_project_models`
  rebuilds `ModelLineup` field by field; the two new keys were missing from
  `current`, from `ModelLineupIn` and from the constructor call, so a project
  with a `.codingdude.toml [models]` override reset both ceilings to `None` —
  precisely the projects that believed they had a cap. The sibling was found by
  sweeping: `models_payload` (the Config panel's view) omitted them too, so a
  GET → PUT round-trip cleared a configured cap. Both pinned.
- **The fix loop carried no limits at all.** `engine.py` `retry_agent.run(...)`
  is part of the same run and its usage is billed into it, but it passed no
  `usage_limits`. Together with the evaluator, the planning reviewer, the
  summariser, memory extraction, the claims auditor and the vision inspector,
  that was seven seams where a run's ceiling did not apply. All now go through
  `limits.spend_limits`, and an AST guard enumerates every `(module, receiver,
  method)` seam a run makes — the main loop's `agent.iter`, then every
  `*.run()` — and fails if any of the ten stops passing `usage_limits`. Proven to
  bite by removing the argument from two of them: the evaluator's `agent.run` and
  the main loop's `agent.iter` each failed the guard with their file and line,
  then both were restored.
- **`[delegation].max_cost_usd` had no validation.** `load_config` read it raw,
  so `0` and `-1` silently meant "no cap" and `true` would have raised
  `Decimal(str(True))` mid-delegation. Now validated at load like `[models]`,
  and `cost_slice` no longer treats a non-positive allowance as unset — a value
  that slipped through becomes a ceiling the delegation is already at, which
  refuses, rather than silently meaning unlimited.
- **A silent `getattr` on the delegation ceiling.** `getattr(ctx, 'usage_limits',
  None)` would have dropped the run's own ceiling on every delegation, and no
  test could see it because they all hand-build the context.
  `RunContext.usage_limits` is a real 2.68 field, so it is accessed directly.
- **The heading sweep missed a 32nd heading.** `## R24 — R22 — File-tools …`
  carries a mismatched id, which the same-id pattern could not match. Guarding
  it needed care: `## R89 — R86 review findings …` is a *legitimate*
  cross-reference where a bare space after a different id is prose. The guards
  now distinguish a stale prefix (id followed by a heading delimiter) from prose,
  and run against the shipped `ROADMAP.md`: every id-heading parses, no heading
  repeats its own id, ids are unique.

**Second and third review rounds.** Four corrections, each a place where the
prose and the code disagreed:

- **The `child_usage_limits` coercion was justified by a failure mode that does
  not exist.** The comment claimed `min()` between a float and a Decimal raises
  `TypeError`. It does not, and a float ceiling is enforced as intended: [probe:
  `python -c "min(0.6, Decimal('0.75'))"` -> 0.6 with no exception;
  `UsageLimits(cost_limit=0.6).cost_limit` -> 0.6, the float kept rather than
  coerced; `check_before_request` with that limit passes at
  `cost=Decimal('0.10')` and raises `UsageLimitExceeded` at
  `cost=Decimal('1.00')`]. The coercion stays — `UsageLimits` keeps whatever type
  it is handed, so without it this seam could return a float while every other
  ceiling is a Decimal — and the comment now gives that reason instead.
- **"Per run" was wrong in four places.** `UsageLimits` is checked against *that
  `agent.run()`'s* own usage, and the auxiliary agents do not share the main
  loop's accumulator, so `max_cost_usd = 2` can be spent per call site rather
  than once per run. `CHANGELOG.md`, `docs/manual/configuration.md`, `limits.py`
  and `config.py` now say "each `agent.run()`" and point at `--budget` for the
  session total.
- **The guard covered four of ten seams.** The main loop (`agent.iter`), the
  evaluator, the planning reviewer, memory extraction, the claims retry and the
  delegation were unpinned while the CHANGELOG claimed a guard test fails if any
  seam stops passing its limits. All ten are enumerated now, which is what makes
  that sentence true rather than aspirational.
- **The round wrote two files with CRLF.** A Python write that omitted
  `newline=''` normalised `run_pipeline.py` (LF throughout its history) and
  `code-design.md` (26 mixed-ending lines) to all-CRLF, so a commit changing a
  handful of real lines carried a whole-file rewrite of both. They were rebuilt
  from the two git blobs so unchanged lines keep their original terminators, and
  the content was verified identical apart from the terminators; the commit's
  stat went from +2,511/-2,289 to +279/-57. The lesson generalises: a
  `git diff --stat` showing a whole file for a small change is a line-ending
  problem, and `git diff --ignore-cr-at-eol` is the probe that separates the two.

**Waived, with reasons.** A `RequestSlice` value object to replace the
`(used_requests, max_requests)` pair, and a cost-ceiling type replacing the bare
`float | None` in four places: real smells, but the config boundary now validates
both, so they are shape improvements rather than correctness gaps, and neither
has a second consumer yet. `child_usage_limits` and `delegation_abort_message`
both derive "which limit bound"; they share `delegation_slice` and the abort path
is pinned by tests on all three branches, so the drift risk is covered rather
than removed.

## R95 — reviewer budget ceiling and the stale docs it left behind

**Problem:** R94-B scaled the reviewer's request budget with the diff's file
count but capped it at 40 — a number reached at sixteen files. The reviewer's
tools are per-file reads, so beyond that the budget stopped growing while the
file count did not: at ~38+ files the unavoidable reads alone exhaust it and
`agent.run` aborts, returning the same "reviewer did not run" refusal R94-B
existed to remove, now with 40 in the message. This repo's own branches sat at
the cap twice (19 files, 33 files → both clamped to 40 while needing 46 and 74).
R94-B's own comment condemns "a budget that refuses before the work"; the
ceiling reintroduced exactly that class, size-blind.

**Design:** treat the request cap as a SPIN guard and nothing else — cost is
bounded separately by `spend_limits` (cost and token ceilings), so the request
cap only has to stop a tool-happy reviewer looping inside the 300s timeout. That
decides the shape: it must sit above any branch this repo actually produces,
rather than at the first round number.

- `_REVIEW_REQUEST_CEILING` 40 → **120** (the floor plus two per file up to 56
  files; the widest branch produced here is 33 files, needing 74).
- The invariant is now pinned by test rather than by comment: below the
  crossover the budget is always at least one request per file plus the floor,
  so the reads a review *must* make can never exhaust it — and the test derives
  the crossover from the constants, so lowering the ceiling again fails with a
  message naming the 33-file branch it would break. Two properties, not one: the
  ceiling must exceed real branch sizes, and the budget must be monotone.
- Residual, documented in the docstring rather than hidden: past 56 files a very
  wide diff may leave the reviewer under-provisioned. Accepted because it stays
  visible — the pass fails loudly (`REVIEW FAILED — …`), so the push gate reads
  the diff as UNREVIEWED instead of publishing it.
- The zero-file floor is correct rather than a clamp: an empty diff has no file
  to read. The one degraded path is *indistinguishable at this seam* —
  `collect_review_diff` returns '' when git cannot answer, which also counts 0 —
  so the docstring says so explicitly and names why it is not a gate hole
  (`require_review` keys off `resolve_base`, never this count).

**Three docstrings documented the bugs that were fixed**, found by sweeping after
the first: `engine.review` still promised "swallows failures and returns \"\""
(false since #266 — `_review_impl` returns a loud string and `engine.review`
passes it through, which is what stops a failed review reading as CLEAN);
`planning.review_diff_findings` said "working-tree diff" (false since R92 #339 —
it is the whole branch against the merge-base, non-empty exactly when a pre-push
review runs); `planning._run_review` said "findings (or '')", which is only true
for a genuine CLEAN. Each was a comment that would teach the next maintainer to
restore the silent-CLEAN class.

**Coverage check, corrected mid-flight:** the ticket first claimed
`review_diff_findings` had no covering test. It has no *direct* caller in a test,
but its contract is pinned transitively by
`tests/test_review_seam.py::test_reviewer_failure_is_not_reported_as_clean`
(a raising model through `engine.review` must yield `REVIEW FAILED … UNREVIEWED`).
The ticket body was rewritten to say that rather than leave an overclaim in the
tracker — the finding was documentation-only.

**Doc closing-out in the same PR.** PRDs #1/#2 and tech designs #2/#3/#4 each
carried an H1 in their body duplicating the heading the read path renders —
including a copy of the status marker, so `[draft]` in the body would have gone
stale the moment the column flipped. All six now start at their first real
section, and each gained an as-built section recording: delivered ticket refs,
which success metrics are test-pinned versus **unmeasured** (M2/M5/M6/M7 need a
pilot; claiming them would be the overclaim PRD #1 exists to prevent), the
deferred follow-ups, and every place where shipping overturned the design. The
material one: tech design #3 said "chat inline cards untouched — packs live in
the Artifacts tab only", and R87-D (#326) shipped a chat card for artifact packs
including wireframes (`frontend/src/cards/chatCards.jsx`). #326 wins, recorded in both
PRD #2 and TD #3.

**Deliberately left open, then closed (#351):** the status column itself.
`PRD_STATUSES` was (`draft`,`active`,`sunset`) — no state meant "shipped" — so
flipping a delivered PRD to `sunset` (reads as retired) or `active` (reads as in
flight) traded one inconsistency for another. #351 added `delivered` as the
fourth state: the tuple, `list_prds`'s ordering CASE (draft → active →
delivered → sunset), the `update_prd` docstring, the Planning panel's select and
the `prds` table's CHECK constraint, which
`Database._widen_status_check` (then named `_widen_prd_status_check`) rebuilds it
in place because
`CREATE TABLE IF NOT EXISTS` never widens an existing one. The bodies are closed
out at that status.

**Sibling, closed at the same time (#352).** `DESIGN_STATUSES` had the same gap —
`draft`/`approved`/`superseded`, no state meaning "shipped" — so tech designs #2,
#3 and #4 read `draft` although R80, R85 and R87 are all `done` (TD #4 even
carries "As-built amendments"). #352 closed it as a port of #351's ladder:
draft → approved → delivered → superseded.

The ticket flagged one objection worth answering rather than overriding:
`approved` (agreed) and "shipped" are independent, and `superseded` is arguably a
second axis, so a single column might be the wrong shape. It is the right shape
because a status answers *where a document stands now*, not *what path it took*:
a document whose work shipped is no longer "agreed but unbuilt", and the only
thing the ladder stops expressing is whether a delivered design was ever formally
approved — a question about process compliance, which the body records. The
alternative (a second `delivered`-style column) would have put two controls on
every row of a compact panel for one bit, and `superseded` stays terminal:
whether it shipped is trivia once something replaced it.

**One seam, two callers.** `_widen_prd_status_check` became
`_widen_status_check(table, check, rebuild_ddl)`: the guard (does this table's
DDL already carry the widened CHECK text?), the transaction, the copy, the
two-step rename. The per-table part is two constants and one call, so a third
document type does not become a third copy of the rebuild. Two details are
load-bearing and were both found by tests rather than by reading: the copy's
column list must come from the rebuilt table *after* it is created (asking
earlier returns `[]` and the INSERT becomes a syntax error), and the rebuilt
table's DDL is compared against a freshly created one for both tables, so
hand-written DDL cannot silently drift from `_SCHEMA`. The copy also keeps ids,
the AUTOINCREMENT sequence and `tech_designs.prd_id` — asserted with
non-contiguous ids (1 and 7) and one NULL `prd_id`, which a renumbering or
column-dropping copy could not survive. A review added the third detail: the
copy's column list comes from the *new* shape, so a column present in the old
table and missing from the rebuild DDL would have been dropped silently — the
rebuild's whole failure mode. The two column sets are now compared and the
mismatch raises before the copy, instead of trusting the subset property; only
the shared columns are copied, so a column the new shape adds takes its own
declared default. And because that refusal is a plain Python raise it does not
travel through `_Connection.execute`'s rollback shim, so the seam rolls back the
transaction it opened itself — otherwise a failed rebuild would hold a
`BEGIN IMMEDIATE` lock for the life of the process (the R57 mode `_Connection`
exists to prevent) and leave a `<table>_rebuilt` for the next commit to pick up.

**Frontend, same reasoning as #351.** The inline
`approved ? success : draft ? warning : muted` ternary rendered any new status as
muted, i.e. `delivered` would have looked exactly like `superseded` — the
collapse the state exists to prevent. It became a `DESIGN_STATUS_TONE` map
mirroring `PRD_STATUS_TONE`, with `approved` moving success → accent so shipped
and agreed are distinguishable.

## #301 ? codegraph boot overlaps the post-run drain

**Problem:** `Engine.run` ran `_boot_project` (project scaffold + codegraph
`sync`/`init`, both subprocess calls) inline on the event loop, *after* awaiting
`_drain_pending_post_run` ? the previous turn's memory-extraction and
claims-audit tail, which can run for a minute or more. Two costs: the boot's
subprocess time was added serially to the tail's wall clock, and the loop was
blocked for its whole duration (no token streaming, no UI poll answers).

**Design:** the boot is started first as `asyncio.create_task(asyncio.to_thread(
self._boot_project, workdir))`, then the drain is awaited, then the boot task is
awaited. The overlap costs nothing when no tail is pending, because a pending
tail is the only thing that was slow. On cancellation between the two awaits the
task is cancelled before re-raising, so a cancelled run cannot leave an awaited
task behind (the thread itself is not interruptible; its result is dropped
instead of never retrieved).

**Why the boot cannot poison the run:** `boot_codegraph` converts a dead or
wedged CLI into `{'status': 'failed'|'skipped', 'reason': ...}` rather than
raising (probed: an exploding runner yields `{'status': 'failed', 'reason':
'OSError: ...'}`), and `CODEGRAPH_BOOT` reports it plus `boot_hint` in the prompt.
The two overlapping phases touch different state: the tail extracts memory and
audits claims, boot scaffolds files and syncs `.codegraph`. The tail does not
refresh codegraph itself, so the index is not written by both.

**The one thing that had to move:** `_boot_project` read the memory store to
decide first-run onboarding. The tail *writes* that store, so reading it inside
the boot thread would have decided "onboarding needed" against a store about to
receive the answer ? a semantic change smuggled in by a perf ticket. The check
moved to `_attach_onboarding`, which runs on the loop after the drain, so the
ordering the serial code had is preserved exactly. `tests/test_engine.py` pins
both halves: the drain observes boot already in flight (a serial boot cannot pass
that assertion), boot runs off the loop thread, the awaited result is what the
trace reports, and no onboarding check may run before the drain closes.

**B, attempted, then refused ? the reason is the interesting part.** The claims
fingerprint (`git diff HEAD`, also a subprocess, also previously an inline
`await`) was first made a second task alongside the boot, so that both overlapped
each other and the drain. A review killed it, correctly: the fingerprint must be
taken *after* the drain, not beside it. The tail the drain waits out is itself a
writer — the claims-retry agent is handed a shell tool, so `npm run build`-shaped
commands can touch tracked files — and a hash taken mid-tail either arms the
#310 gate for a turn that changed nothing (real retry spend) or, if the tail
reverts a file, misses the change entirely. My justification for the overlap only
covered the scaffold, which does create-if-absent only; it never considered the
other writer in the frame. So the fingerprint stays where it was after the drain,
still on a worker thread (loop-stall removal, which was the b3817ad fix), and its
off-loop move now has a test it never had. Overlap for its own sake would have
traded a correctness property for milliseconds.

**What the reviews changed here.** Four findings, all real. (1) "boot cannot
raise" was too strong: `boot_codegraph` guards its subprocess seam, but
`_has_healthy_index` / `index_is_stale` probe the filesystem unguarded and an
unreadable `.codegraph` raises `PermissionError` — and this boot is awaited on the
run's critical path, so that would kill a run before its first request.
`_boot_project` now converts any exception into a failed status, pinned at both
levels by `test_boot_failure_degrades_instead_of_killing_the_run` (probe:
patching `_has_healthy_index` to raise yields `{'status': 'failed', 'reason':
'PermissionError: unreadable .codegraph'}`), which also runs a whole turn and
asserts the answer still arrives. (2) The onboarding-ordering test passed against
the serial code too; it now asserts `boot-end` precedes the onboarding read,
which the pre-change shape cannot satisfy. (3) The onboarding *read* was the next
unprotected statement: a store error there kills a run and leaves an empty
session row for #305 to resume into, and the pipeline's directive builder makes
the same call. The guard belongs in the seam rather than at either call site, so
`onboarding.onboarding_needed` now answers False and warns when the store read
fails — that is its module contract ("it never blocks a run") written as code, and
one guard covers both callers. (4) The B attempt above, reverted.

**Not changed, deliberately:** the drain's 300s bound. Bounding it tighter is a
semantics change (which tails get dropped) that the ticket text defers to
operator sign-off; it stays as-is with the overlap, which was the free half.

## R100 — per-conversation OTel recording: switch, attribution, Traces panel

**Problem.** R93-C made spans possible and then left three gaps that made them
unusable for the stated purpose ("understand what the agent did, in one
conversation"). (1) The only switch was global, so the choice was record
everything forever or record nothing — one `chat` span carries 70-113KB of
prompt, instructions and repository code. (2) No attribution: `gen_ai.
conversation.id` is pydantic-ai's own UUID7 per run, minted in
`pydantic-ai`'s own `Conversation.conversation_id` default factory, and no
CodingDude surface knows it. (3) No
reader: nothing under `src/codingdude/` touched the store, and `WaterfallPanel`
is built from the JSONL event trace, not spans.

**Design — three seams, no new dependency.**

1. *Consent* (`tracing.configure_tracing`): `enabled: bool | None` overrides
   `[telemetry] enabled` per run; `None` means "the config decides". One worker
   process executes exactly one run (ADR-0002), so per-run consent is
   per-conversation consent without any mid-process reconfiguration — which
   matters, because `logfire.configure` cannot be undone once it has installed
   the global provider and span processor.
2. *Attribution*: the same call passes `session_id`/`run_id` into logfire's
   `resource_attributes` (the real parameter name in logfire 5.3.0 — checked
   against the installed signature, not assumed), so `codingdude.session_id`
   rides every span in the process: `chat`, `execute_tool`, `invoke_agent` and
   each delegation.
3. *Reading* (`codingdude.otel`): JSON-RPC to the running viewer. The DuckDB
   file is never opened. DuckDB is single-writer and the viewer holds the file
   read-write for its whole life, so a second process cannot take the lock; the
   viewer's own guide says to reuse the running process and never stop one you
   did not start. `GET /openrpc.json` documents the method (`query`, params
   `{sql, limit}`) and `POST /rpc` serves it — both verified live before the
   module was written.

**Logic and the two traps the implementation is shaped around.**

- The RPC takes **raw SQL with no parameter binding**, so the session id is the
  injection boundary: `valid_session_id` allowlists `^[A-Za-z0-9_-]{1,64}$` and
  the endpoint answers 400 otherwise. Rejecting beats escaping — an escaped
  value could still name the wrong conversation.
- `start_time`/`end_time` are UBIGINT **nanoseconds**; 1.79e18 exceeds
  JavaScript's `2^53`, so the browser would round every timestamp to the nearest
  256ns. Conversion happens in `_ns_to_iso` (integer arithmetic via `timedelta`,
  never a float) and the API emits ISO strings plus float seconds.
- The projection deliberately omits `gen_ai.input.messages`,
  `gen_ai.output.messages` and `gen_ai.system_instructions`. Tokens, cost and
  timing answer "what happened"; the message bodies would ship repository code
  into a browser panel and make it unusable.
- A viewer that is not running is a *state*: `reachable: false` with the reason,
  HTTP 200, and the panel explains it. Only an invalid id is a client error.
- The dot beside the checkbox reports the collector leg separately from the
  switch, because `BatchSpanProcessor` drops spans on its own thread: an
  unreachable collector produces a normal-looking run and no traces at all.

**Impact — checked upstream and downstream.**

| touched | upstream (who calls it) | downstream (what it calls) |
| --- | --- | --- |
| `tracing.configure_tracing` | `worker.run` only | logfire `configure` + `instrument_pydantic_ai`; contract "never raises, warn once" unchanged |
| `worker` CLI | `server.start_run` argv | `configure_tracing`; new flag is tri-state so an absent flag keeps old behaviour |
| `RunIn` / server | the frontend run POST, CLI clients | worker argv; `body.telemetry is None` adds nothing |
| `config.load_config` | every process | new `viewer_endpoint` degrades to default on a typo — it must not switch tracing off the way a bad `otlp_endpoint` does |
| `src/codingdude/otel.py` | `telemetry_status`, `session_otel_spans` | httpx POST to the viewer; never the DB file |
| catalogue/panels | `Workspace` COMPONENTS registry, palette, `panelListFor` | new `otel` topic in `sessionTopics`, gated like `trace` |

Existing seams reused rather than reinvented: `yolo`'s plumbing for the run
flag, `TopicPanel`+`useSessionData` for the panel, `_test_app`/`fake_popen` for
the endpoint and argv tests, `validate_otlp_endpoint` for the new URL key.

**Alternatives rejected.** (a) Opening `telemetry.duckdb` directly from the app
— fails or races the viewer's lock, and would break exactly when a viewer is
running, i.e. always. (b) Turning tracing on for every run once `enabled = true`
— that is the status quo that made recording unsustainable. (c) Writing
`config.toml` from the checkbox — one file write per click, for a decision that
is per run. (d) A `duckdb` Python dependency — unnecessary weight for a
read-only view another process already serves.

**Verification (2026-11-18).** Probe through the shipped seam: `configure_tracing
(cfg, enabled=True, session_id='probe-r100')` → span `codingdude-r100-probe` →
`otel.session_spans('probe-r100')` returned it with a correct ISO timestamp,
`duration_s 0.011`, `status unset`, and `session_spans('probe-r100-other')`
returned 0 (isolation). Both endpoints exercised against the live viewer:
`/telemetry/status` reported every leg; `/sessions/probe-r100/otel/spans`
returned HTTP 200 with the span; a 65-character id returned 400. Backend: 70
tests in the two affected files, ruff clean, mypy clean (84 files). Frontend:
328 vitest tests, `npm run build` ok.

## #362-#364 - cache policy, dirty build stamp, and the store rule enforced

**Problem.** One concrete symptom - the footer read `ui v0.4.0+541bfb5` while
`/health` reported `srv` as the branch HEAD while the footer named the base
commit the bundle was stamped with - produced three defects. (a) The built
frontend was mounted as plain `StaticFiles`, which sends no `Cache-Control`, so
`index.html` (the only file that names the content-hashed assets) fell back to
heuristic caching and a pinned copy kept asking for filenames that no longer
existed. (b) `vite.config.js` stamped `git rev-parse --short HEAD` without
asking whether the tree matched it, so a bundle built from uncommitted code
advertised a clean commit. (c) "the read path never opens the store" lived in a
docstring with nothing testing it.

**Design - one seam per defect, no new dependency.**

1. *Cache policy* (`server.cache_control_for`, `_CachedStaticFiles`): the mount
   states the policy instead of leaving it to the browser. Files under
   `assets/` are content-hashed, so they are `public, max-age=31536000,
   immutable`; everything else is `no-cache` - revalidate, not "do not store",
   so the follow-up 304 keeps it cheap. `StaticFiles.get_response` is the
   override point; `_frontend_dist()` exists so the mount can be pointed at a
   throwaway tree instead of requiring a real build.
2. *Build stamp* (`frontend/buildStamp.js`): `gitSha(exec)` appends `-dirty`
   when `git status --porcelain` is non-empty and returns `unknown` with a
   warning when git cannot be run. Extracted from `vite.config.js` so the four
   states are unit-testable through an injected `exec`.
3. *The store rule* (`tests/test_otel.py`): the module source is parsed for
   import statements naming `duckdb`, the read path is executed under a
   meta-path watcher that records any `import duckdb`, and a negative control
   proves the watcher fires.

**Review round on this diff (four findings, each verified in the code first).**

- The trace switch was *seeded* from `/telemetry/status` into the same state the
  persistence effect reads, so the config default was stamped into
  `localStorage` as if it were a choice and a later `[telemetry] enabled` change
  could never take effect in that browser - contradicting both the comment
  beside the persistence effect and the CHANGELOG. The seed is gone:
  `traceSwitchState` already resolves `null` against the status payload for
  display, so `null` now genuinely means "the config decides".
- `traceSwitchState(null, null)` rendered "recording is off for this run" while
  no override is exactly what lets the config win. It now resolves to an
  explicit `unknown` state whose text says the config decides.
- `validate_otlp_endpoint` accepted `http://127.0.0.1:abc` (prefix check only)
  and `otel.collector_reachable` read `.port` outside its guard, so that value
  500'd `/telemetry/status` instead of failing as a config error. Validation now
  reads `.port` and `.hostname` at the seam; the probe catches `ValueError` and
  answers `False` at its own boundary.

**Impact - checked upstream and downstream.**

| touched | upstream (who calls it) | downstream (what it calls) |
| --- | --- | --- |
| `server.cache_control_for` / `_CachedStaticFiles` | the `ui` mount in `create_app` only | `StaticFiles.get_response`; headers only, no routing change |
| `server._frontend_dist` | `create_app` | `Path` only; identical in production |
| `frontend/buildStamp.gitSha` | `vite.config.js` define block | `child_process.execSync`; the footer string gains a suffix at most |
| `config.validate_otlp_endpoint` | `load_config`, both telemetry keys | `urlparse`; a stricter reject degrades to the default, never a boot failure |
| `otel.collector_reachable` | `/telemetry/status` | `socket.create_connection`; still boolean, never raises |
| `App.jsx` `otel` state | `Prompt` checkbox, `startRun` | `localStorage`; `null` survives a load, so the config keeps deciding |
| `otelView.traceSwitchState` | `Prompt` | pure; adds an `unknown` state, no API change |

Seams reused rather than reinvented: `StaticFiles` (overridden, not replaced),
`_test_app` for the header tests, the existing endpoint parametrisation in
`tests/test_otel.py`, and `validate_otlp_endpoint` for the config seam.

**Alternatives rejected.** (a) A blanket `no-store` - makes every reload refetch
hashed assets that can never change. (b) A service worker - heavier than one
header per response for the same guarantee. (c) `git diff --quiet` instead of
`status --porcelain` - blind to untracked files, which is exactly the state a
first build is in. (d) Catching `ValueError` inside `/telemetry/status` - hides
the cause and leaves a malformed config silent.

**Verification (2026-11-18).** Plain `StaticFiles` over the same files answers
`cache-control=None` for `/` and `/assets/app-abc123.js`; `_CachedStaticFiles`
answers `no-cache` and `immutable`, and a conditional request returns 304 with
the policy intact: 10 tests in `tests/test_static_cache.py`. `npm run build` on
a dirty tree inlined `Dh="cc320f7-dirty"` as `__GIT_SHA__` in the workspace
chunk - a pre-squash branch commit - so the stamp named a commit whose content
was not in the bundle. With `import duckdb`
temporarily added to `otel.py` and a stub `duckdb` on `PYTHONPATH`,
`test_the_module_never_names_duckdb_in_an_import` failed with
`assert 'duckdb' not in {'__future__', 'datetime', 'duckdb', 'httpx', ...}`;
reverted, `tests/test_otel.py` passes in full. `urlparse(...).port` raises
`ValueError` for both `http://127.0.0.1:abc` and `:99999`, and
`collector_reachable` now answers `False` for each.

## #382 - the build stamp answers about the bundle, and the bundle is tied to HEAD

**Problem.** Two ways the footer stamp misdescribed the running code (R104).
(a) `gitSha` ran `git status --porcelain` with no pathspec, so it answered "is
the repo clean?" rather than "does this bundle match the commit it names": a
ROADMAP bookkeeping edit stamped a byte-identical UI build `-dirty`. (b)
`frontend/dist` is gitignored and built on demand, so nothing tied the served
bundle to HEAD - after a merge the stamp went on naming the old commit until
somebody rebuilt by hand. The stamp could cry dirty on a clean UI and name a
commit that was not the code being served.

**Design - scope the probe, publish the stamp.**

1. *Scope* (`frontend/buildStamp.js`): `BUNDLE_INPUT_PATHS` is the list of
   things Vite compiles, copies or reads (the sources, the `public` tree, the
   HTML entry, and the configs), and the probe is
   `git status --porcelain -- <those>` run with `cwd` pinned to the frontend
   root, because pathspecs are relative to git's cwd and the build may be
   started from either the repo root or `frontend/`. `-dirty` therefore means
   "this bundle's inputs differ from `<sha>`".
2. *Publish* (same module): `writeBuildStamp(outDir, {sha, builtAt})` writes a
   build-stamp.json sidecar next to the index.html the build produced. Vite
   inlines `__GIT_SHA__` into hashed JS where the server cannot read it, so the
   sidecar is where the same value becomes machine-readable; `vite.config.js`
   computes the stamp once and feeds both readers (the `define` block and a
   `writeBundle` plugin), so there is still one stamp builder.
3. *Observe* (`server._ui_stamp`): `/health` gains a `ui` object - the bundle's
   `sha`, its `built_at`, and `stale`, which is the comparison of the stamp's
   base sha (a `-dirty` suffix stripped) against `_git_sha()`. `None` when
   there is no sidecar, and `stale` is `None` when either side is unknown
   (the build stamps the literal `unknown` when git could not be run).

**Impact - checked upstream and downstream.**

| touched | upstream (who calls it) | downstream (what it calls) |
| --- | --- | --- |
| `buildStamp.gitSha` | `vite.config.js` define block | `execSync` with an added pathspec and cwd; same return shape |
| `buildStamp.writeBuildStamp` | the `writeBundle` plugin in `vite.config.js` | `node:fs`; writes one file into the build output |
| `server._ui_stamp` | `/health` only | reads the sidecar; never raises, missing/unparseable is `None` |
| `/health` payload | the UI, the CLI status probe, tests | additive `ui` key; existing keys unchanged |

Seams reused rather than reinvented: `_frontend_dist()` and `_test_app` from
`tests/test_static_cache.py`, the injected `exec` fake in the vitest suite, and
the `gitSha` seam itself (#364) rather than a second stamp builder.

**Alternatives rejected.** (a) A content hash of the inputs - a second source
of truth about what the bundle contains, and it still cannot answer "which
commit". (b) Building at landing time - the bundle is a local, gitignored
artifact; a merge does not rebuild it and no daemon does. (c) Comparing mtimes
of the sources against the assets - what R104 measured by hand, and exactly the
"detective work" the ticket asks to remove. (d) Excluding the test files under
`frontend/src` with pathspec magic - a regex-shaped maintenance burden for a
rarer misfire than the one being fixed.

**Verification (2026-12-21).** Measured with three real builds against the
commit that became #382. The values below are build-stamp output, so the sha is
written `<head>` rather than as a commit to check out: clean tree -> stamp
`<head>`; a ROADMAP.md-only edit -> stamp `<head>` (the defect: it stamped
`-dirty`); a `frontend/src` edit -> stamp `<head>-dirty`. `/health` answers `ui`
as `{"sha": "<head>", "built_at": "...", "stale": false}`, `stale: true` for a
sidecar naming another commit, and `false` for the same commit stamped `-dirty`.
8 vitest tests in the stamp suite (351 across the frontend), 6 in
`tests/test_ui_stamp.py`.

## #361 - tracing at the engine entry points, not the worker

**Problem.** `configure_tracing` was one line in `worker.run()`: of the four
`Engine` construction sites, only the interactive chat run emitted spans.
`worker.review()` (`--review`), headless (`cli.py`) and `evals.replay()` are all
real agent runs — the review and evaluator paths are among the most expensive —
and none of them appeared in the store that R100 sells as "monitor individual
conversations". The ticket's own objection is why the fix is not the line copied
three times: only the engine knows the session id a run writes to. Headless and
`evals.replay` mint theirs inside `Engine._ensure_session`, so a worker-side call
can only ever attribute callers that already know the id.

**Seam.** The call moves into the two engine entry points that execute agent
runs:

| entry point | correlation id | override |
|---|---|---|
| `Engine.run` (after `_ensure_session`) | the id the run writes to — minted or given, including the #305 re-create-under-the-same-id path | new keyword-only `telemetry: bool \| None` |
| `Engine.review(session_id)` | the reviewed session | none — the config default decides |

`worker.run()` keeps its `--telemetry`/`--no-telemetry` choice but forwards it
through `engine_run_kwargs` instead of acting on it, so the choice cannot be
dropped between CLI and engine (the H2 precedent: `--fix-loop` was parsed and
never forwarded). `evals.replay()` passes `telemetry=False`: it drives a
scripted model, so its token counts are simulated and must not enter a store
read as real spend.

**Alternatives rejected.** (a) Copy the call into all four sites — three of them
have no id at that point, so the spans would either be unattributed or need a
second id invented at each site. (b) Configure in `Engine.__init__` — construction
happens before the session exists and in tests that never run. (c) Trace the eval
replay — fabricated usage in the same table as real spend. (d) Give the CLI a
`--telemetry` flag — the chat switch is a conversation affordance; automation
follows the config default, and the gap is recorded rather than hidden.

**Known gap, recorded not papered over.** A review spawned from a conversation
whose owner turned the trace switch off still records when `[telemetry] enabled`
is on: `POST /sessions/{id}/review` carries no telemetry field, so the
subprocess can only see the config. Closing it needs a field on that endpoint.

**Verification (2026-11-19).** RED before the change: six new tests in
`tests/test_tracing.py` failed — the source guard reported
`configure_tracing belongs at the engine entry points only; found: worker.py`,
`engine_run_kwargs` raised `KeyError: 'telemetry'`, and `Engine.run` /
`Engine.review` never called tracing. GREEN after: `47 passed` in
`tests/test_tracing.py` (25.3s), including the source-scan guard that fails if a
call site reappears outside `engine.py`.







## #374/#373/#365: one skip rule, relative imports, and a false premise

Three open tickets closed together: two real defects in the analysis walkers and
a third whose stated cause did not survive its first probe.

### #374: the skip rule had a parts-aware half that no walker called

`tools.skip_dir` (R75/#255) answers "is this one *directory name* outside the
project?" — `SKIP_DIRS`, any `.venv*` sibling, plain `venv`. Ten walkers collect
files with `rglob` and then filter with `any(part in SKIP_DIRS for part in
rel.parts)`: the same question, one rule short. `SKIP_DIRS` holds neither
`.venv-verify` nor `venv`, so third-party copies were read as project source —
24,736 of this repo's 25,122 walked files. The failures are wrong answers, not
slow ones: a site-packages copy of `tools.py` counts as a dependent, its
functions as project definitions, its `import x` lines as call-graph edges, and
its thousands of `.py` files as the language mix.

**Decision.** Add `tools.skip_parts(rel, extra=..., keep=...)`, the parts-aware
twin, and migrate eighteen call sites across eleven modules: the seven the ticket
listed (both deadcode walkers — the tree-sitter one carried its own private
set), the two private bare-name copies in `onboarding.detect_conventions` and
`codegraph_boot.index_is_stale`, `delegation._iter_target_files`, the two
server scans that hand-rolled the `.venv*` prefix while still missing plain
`venv`, and the Explorer tree fetch. A caller needing an extra
subtree passes `extra` (semantic's `reference/`, deadcode's `dist`/`.next`/
`build`, the staleness scan's `.codegraph`/`.codingdude`); a caller scanning for
*output* rather than source passes `keep=ARTIFACT_KEEP`, because a screenshot
lands in `.scratch` and an artifact scan that skipped it would hide the very
file it exists to report.

**The rule now defends itself.** `tests/test_skip_rule.py` carries one
side-venv-decoy test per migrated walker plus a source-scan guard that fails if
any module outside `tools.py` defines a SKIP* set again. The fork, not the
individual site, is what the defect was: ten walkers answered the same question
slightly differently, and the independent review of this change found an
eleventh site (deadcode's tree-sitter walker), three more (the render scans and
the Explorer tree fetch) and ast_tools' two nested walkers, none of which a
grep for `SKIP_DIRS` by name could see.

**Alternatives rejected.** (a) Rewrite all ten walkers to prune with `os.walk`
like #371 — the predicate is the contract; the traversal shape is a separate,
measurable change (they still pay the walk, they no longer read the files). (b)
Keep one `skip_dir(name)` and call it per part at each site — that is what each
site must get right ten times, which is the defect. (c) Fold the private sets
into `SKIP_DIRS` — `.codegraph` is indexed state, not global noise, and widening
the shared set would hide a project's own `reference/` from tools that should
see it.

### #373: a relative import is a dependency, and the level was being dropped

`_py_imports_of` read `node.module` and ignored `node.level`, so `from .tools
import X` produced `tools`. `_module_name` yields `codingdude.tools`, so the two
never matched: an intra-package edge was invisible whenever the package prefix
was omitted, which is the house style — 49 of this repo's 80 modules import
relatively and only 16 carry an absolute sibling import. The graph's whole job
is to say what a change touches, and it was understating it.

**Decision.** Resolution needs the importer's package, which the old signature
could not supply: `_py_imports_of(text, package)` with `_package_of(rel)` (a
module inside a package maps to that package's dotted name; a package's own
`__init__.py` maps to the package itself, since a package's module name *is* its
package) and `_relative_base(package, level)`, which returns `None` when a level
climbs past the root — an ImportError at runtime, not an edge to invent.
`from . import x` resolves to `base.x`: Python imports the submodule when one
exists, and a changed file is the only thing that can match.

**The pre-filter had to move with it.** #371 kept `ast.parse` off irrelevant
files by requiring the changed module's *first* segment in the text. Every
relative import spells only the last segment (`from .b import V` contains `.b`,
never `pkg`), so that filter would have dropped exactly the dependents the fix
adds — the graph would have stayed wrong while starting to look right. It now
keys on last segments with identifier boundaries (a one-letter module name must
not match every word in the file, or the walk pays full parse cost again).

**Measured on this repo**, `impact_graph` for `src/codingdude/tools.py`:
27 → 54 dependents (28 src-side, where only the two absolute importers
appeared), 0.62s → 0.37s (median of three warm runs, the base side probed in a
worktree at `8799569` so corpus and disk cache differ; the earlier 0.43s figure
did not reproduce on re-measurement);
`src/codingdude/impact.py`: 1 → 2 (`server.py` appears). The wall clock tracks
machine state, not the change — the dependents are the finding.

**Verification.** RED at `8799569` with the final tests copied into a worktree
and only the rule added, so every failure is a walker or a resolver, not a
missing helper: `19 failed, 29 passed` — 14 in `tests/test_skip_rule.py`
(one decoy assertion per migrated walker, the SKIP*-set guard, and the
artifact/`keep` behaviour) and all 5 new impact tests. GREEN after: 33 passed
in `tests/test_skip_rule.py`, 16 in `tests/test_impact.py`, full suite 1563
passed / 1 skipped, ruff and mypy clean. One walker test was added after that
run and red-proved on its own: at `8799569` the nav/generic walkers answered
`find_definition` with `.venv-harness/...`, `.venv-verify/...` and
`venv/...` copies of the decoy definition.

### #365: the premise, not the code

The ticket read "`evaluate_work` runs an `Agent` in the server process", inferred
from a grep for `Engine(` that found the evaluator absent from the four engine
construction sites. The inference is wrong: `WorkEvaluator` is constructed in
`plugins.build_all` (`src/codingdude/plugins/__init__.py:289`), `build_all` is
called by `Engine.__init__` (`src/codingdude/engine.py:986`), and `server.py`
contains no agent construction, no `build_all`, and no tracing setup at all. An
evaluator pass therefore runs inside the caller's process — worker, CLI or
review mode — where the caller's own entry point already configured tracing:
`Engine.run` (`src/codingdude/engine.py:548`) for a worker or CLI run,
`Engine.review` (`src/codingdude/engine.py:297`) for review mode. Those two
lines are the only `configure_tracing` call sites in `src/` besides its own
definition, which is why the evaluator needs neither a third one nor a
subprocess. Its spans export under that run's session id like any other
agent. No ADR-0002 boundary is crossed and no second configuration site is
needed. The durable
outcome is the docstring correction in `tracing.py` naming the evaluator
explicitly, so the next reader does not re-derive the same false negative.

## R103 — the map: a vendored payload, its own panel, and two sandboxes that must stay apart

**Decision: floorplan is core, and core means it ships.** The adapter was
written first with a path-resolved payload (`floorplan_home()`: explicit > env >
`vendor/floorplan`), and resolving from a path while the copy is optional leaves
a core surface whose only possible answer on a fresh install is "not available".
So `vendor/floorplan` is a verbatim copy of upstream `skills/floorplan` at
upstream commit 94f81b4 (57 files, 2,969,661 B) with
`vendor/floorplan/CHECKSUMS.sha256`, its licence files and
`vendor/floorplan/VENDORED.md`. `tests/test_floorplan.py::test_the_vendored_copy_is_the_default_and_matches_its_checksums`
proves both halves: with no argument and no env var the vendored copy is what
resolves, and every hash in the file still matches the bytes on disk.

Vocabulary note, because it was a real defect rather than a nit: the module and
its messages used to call this "a node skill" and the helper was `_skills_dir`.
That is upstream's packaging talking — floorplan ships its scripts as a Claude
skill directory, and our adapter resolves that *shape*, not the concept. In our
tree it is a core module, so the wording, the docstring and the helper name now
say floorplan.

**The query CLI is generated, not shipped.** The builder writes it into the map
output dir (21,784 B, from `vendor/floorplan/assets/query-cli.mjs`) beside a
small viewer server. So `REQUIRED_SCRIPTS` stays the scanner and the builder —
a fresh copy has no generated CLI, and requiring one at locate time would reject
every legitimate copy. The `map_query` tool (#378) reads it from the built
output.

**Two sandboxes, deliberately different.**
- `frontend/src/panels/dock/Artifacts.jsx` renders every artifact with
  `sandbox=""` — no scripts. That is the right posture for chat-authored HTML.
- `frontend/src/panels/dock/Map.jsx` renders the map with
  `sandbox="allow-scripts"` and no `allow-same-origin`: the page's own inlined
  JS runs on an opaque origin, so it cannot touch this app's DOM, localStorage
  or session cookie.

They must never be merged. Merging means either the map is a blank rectangle
(floorplan draws with JS) or every artifact gains script execution.
`frontend/src/map.test.ts` pins both the presence of `allow-scripts` and the
absence of `allow-same-origin`, so "add same-origin so a fetch works" fails a
test rather than quietly widening the boundary.

**The page is served, not stored.** `GET /sessions/{id}/map` streams the page
`map_frame_page()` resolves — `<config home>/maps/<slug>-<hash8>/index.export.html`
when that copy is current, else the build's own `index.html` (#381) — with
`no-cache`; `/map/state` returns
`{built, reason, path, bytes, built_at, available, detail, running}`. An artifact
payload would be re-serialized on every artifacts poll (2.6 MB), and a sandboxed
frame reports no load failure to its parent — hence the JSON state, which is what
lets the panel say "no map yet, expected `<config home>/maps/<slug>-<hash8>/index.html`"
instead of showing a blank rectangle. `floorplan.map_page()` / `map_graph()` are the
single definition of where a build lands, shared by the adapter, the routes and the
`map_build` tool. `_map_state()` is that answer written once: `/map/state` returns it
and `POST /map/build` returns it again as the build's settled `state`, so a success
draws the frame without a second round trip.

**The frame is served floorplan's exported copy (#381).** The built page carries
an Ask bar that shells out to a `claude` or `codex` CLI this adapter never runs,
so inside the sandboxed frame it is a permanently disabled strip reading "Asking
is unavailable" across the bottom of the diagram. Upstream already has the switch
for that case: `serve.mjs --export` writes a copy with `meta.exported` set, which
hides the bar, skips engine detection and never fetches `/api/ask`. So the pair
runs that same path after a successful build, into
`<map dir>/index.export.html`, and `map_frame_page()` is what both the route and
`/map/state` read — there is no second implementation of the transform to keep in
step with floorplan's Export button. It is a projection, not a replacement:
`map_page()` stays the build's own page, and the fallback carries the weight — the
copy is served only when it is *strictly* newer than the build's page, so a
rebuild whose copy failed (or whose copy landed in the same filesystem clock tick,
which is not evidence of anything) shows the build page, dead bar and all, rather
than the previous build while the panel says "built". The copy is written to a
per-call uuid sidecar and published with `tools._replace_with_retry` (R24 #38),
because the frame may be holding the copy being replaced and that lock is
transient; an empty copy is treated as the same class of failure as a non-zero
exit, since exit 0 is not proof a page was written. Every failure is a warning
beside the build's own, never a failed build: a map without the copy is still a
map. `health` is excluded on purpose — floorplan's health scan is heuristic and
flags a HIGH "unprotected-endpoint" on routes that do carry
`Depends(authorize)`, and presenting a verdict we know to be wrong as ours is
worse than omitting it.

**Where that directory is (decision #107).** The map dir sits under the config
home, keyed on the resolved workdir (`slug-sha256[:8]`), not in the project.
Upstream co-locates everything in `<root>/floorplan/` and gitignores the whole
folder; a derived 3 MB page has no business inside someone's repository, and with
`--out` given floorplan never touches the scanned root (`build.mjs:44`
short-circuits, `scan.mjs:229` skips its own gitignore). All four of its inputs —
`<map dir>/architecture.json`, `<map dir>/descriptions/`,
`<map dir>/recent-work.json`, `<map dir>/scan.json` — are read from the out dir,
so the map dir is self-contained and moving it moves everything.
`MAP_DIRNAME` was retired: `SKILL_DIRNAME` now names only the upstream packaging
directory that checkout discovery probes.

**The trigger (#379).** A panel that can only say "not built" is not a seam, it is
a dead end: `scan`, `build` and `available()` had zero production callers, so the
empty state's only action ("Check again") re-asked a question whose answer could
not change. Three surfaces close it, and they exist because a map the agent just
changed is the map worth reading:

- `POST /sessions/{id}/map/build` — the human's button;
- `map_build` (`floorplan.build_floorplan_toolset`) — the agent's, so it can
  refresh *before* pointing a human at the map;
- `/map/state`'s `available`/`detail`/`running` — so "node is not on PATH" is
  never rendered as "no map yet", which would send the reader to a button that
  cannot work.

*A bounded wait, then 202.* The pair is two bounded subprocess calls (measured
2.1 s scan + 1.0 s build on this repo at 621 files, against `SCAN_TIMEOUT` 120 s
plus `BUILD_TIMEOUT` 180 s), so the ordinary answer is the receipt itself. The
route still refuses to hold a request open for minutes on a large tree: it waits
`MAP_SETTLE_BUDGET_S` (20 s) and answers **202** with `started` and the current
state if the pair is still running, leaving the build on a tracked task and the
panel polling `/map/state` — the surface it already has. `<map dir>/build.json`
exists for exactly that path: after a 202 the request is gone, so the finished
build's outcome has to be on disk or the poll could only ever say "not built",
which is what the reader already knew. Status is 200 whatever the build did,
because the reason is the payload; a non-2xx becomes an exception string
(`frontend/src/api.ts:134` composes `status statusText: body`), so the panel
would show a composed line where floorplan's own words belong. The 409 is the
one exception, and it is handled rather than rendered as a dead end: its
message goes to the panel's notice slot above a still-usable panel, and is
cleared when a page exists. 404 for an unknown session.

*One build at a time, and a lock that cannot wedge.* Two builds write the same
output paths, so the second is refused (409) rather than queued behind a wait
nobody can bound. `<map dir>/build.lock` is claimed with `touch(exist_ok=False)` —
check and claim in one operation, so simultaneous requests cannot both win. A lock
older than `LOCK_STALE_AFTER` (both timeouts plus a margin) is **taken over**, not
honoured: a build that died between the touch and the unlink would otherwise
refuse every later build for ever, and the map is derived state, so rebuilding it
is always safe. That is the wedge class #368 removed, applied before it could
appear here. The tool turns the conflict into a sentence rather than an exception —
the agent may simply have raced the panel's button.

*One availability answer.* `available()` answers "is node on PATH and is there a
copy to drive", bounded, and `/map/state` awaits it — so the panel's view and the
adapter's precondition cannot drift into two answers. It was briefly split into a
spawn-free twin for the polled route and that was the wrong trade: two functions
answering one question is the drift, and one bounded probe per panel open is not
worth a second name. The missing-node message is one constant (`NODE_MISSING`),
not the four copies it had grown into, and a test asserts it appears exactly once.

*The inputs author themselves (#376).* `build_map` used to check for
`<map dir>/architecture.json` by name, before the scan, and answer "#376 has not
authored it yet". That went with the ticket: `_build_pair` now runs scan ?
author ? build, and `floorplan_inputs.author()` writes the three files floorplan
cannot derive. Authoring *after* the scan is the design, not merely the order:
the scan is the list of files the builder assigns, so every glob written into
`<map dir>/architecture.json` is a measurement instead of a guess, and `validate()` mirrors
`build.mjs:236`'s "matches no included file" check as an **error before the build
is spent** ? the builder only *warns*, and a warning is how the first probe of
this feature shipped 5 paths that claimed nothing, with 30.5% of files left
unassigned. The pair refuses to build inputs it could not author, so a scan with
nothing on the board stops at the author rather than drawing an empty board.

*What the author is allowed to say.* Every field traces to a fact on disk; the
ones that do not are left out, and the builder's per-field report names them:

- `project.name`, `summary`, `entrypoints` ? `pyproject.toml`'s own `[project]`
  block, and `[project.scripts]` targets resolved to files that are in the scan
  rather than assumed to exist.
- Chips ? one per directory that actually owns files, at depths 1?3, each depth
  with a file count that earns it. Deeper directories stay folders: floorplan
  groups a node's own folders past ~24 files, so a chip per leaf directory would
  say the same thing twice. Two passes, because a directory big enough to earn a
  chip can still own nothing once deeper chips claim its files ? `src` does
  exactly that on this repo.
- `label` ? the repository's own word, mechanically (`src` ? Source, `cli` ? CLI,
  `.codingdude-seed` ? Codingdude Seed). A label never asserts a purpose the
  directory does not have.
- `summary` ? the area's `__init__.py` docstring, or nothing at all. An absent
  summary is reported by the builder; an invented one is a sentence nobody wrote.
- `<map dir>/descriptions/repo.json` ? module and handler docstrings, first
  sentence, Python only: every JS file here opens with the licence header, so
  "first comment" is the licence. No handler in `server.py` has a docstring, so
  the file carries no routes and the builder's report says so.
- `<map dir>/recent-work.json` ? the included files `git status` reports as
  changed, titled with the chip that owns most of them, so the card names the
  part the reader is looking at. A failing `git status` becomes a note on the
  receipt, never an empty file that would read as "nothing changed".

One file for descriptions rather than one per module: upstream splits them so
parallel agents can write without colliding, and this author writes them all in
one pass, so a second file would only add a way for two of them to disagree.

*The agent's half (#378).* `map_query(verb, query, kind)` wraps the CLI the
builder generates into the map dir (`build.mjs:655`), over the `<map dir>/graph.json` beside
it, so the tool resolves one directory through `map_dir()` rather than a second
copy of the layout. Four verbs, all read-only, bounded like every other call and
capped at `QUERY_MAX_CHARS` with the cut announced. The two ways it can be absent
are separate answers, because one of them is a wild goose chase: no graph means
"build one first", a graph without its CLI means the payload changed shape. An
unknown verb is answered from `QUERY_VERBS` without spending a subprocess, and
the generated CLI's own `{"error": ...}` (it exits 1 on a miss) is handed back rather
than dressed up as our failure.

*What the UI walk found (#380).* Two of its three findings were real, and both
were mine. The Memory-panel "crash" was `frontend/src/workspace/panels.jsx`
importing the map component as `Map` while using `new Map()` for the structure
list further down the same file: that line constructed a React component with no
arguments and threw "Cannot destructure property 'sessionId' of 'undefined'".
The import is aliased now, and `frontend/src/map.test.ts` pins the class by
scanning every module in `src` for an import binding that shadows a JavaScript
built-in. eslint cannot do it: `no-undef` is satisfied because the name *is*
defined, and `no-redeclare` with `builtinGlobals` covers the global scope, not a
module's ? both shapes were probed against the real config before the test was
written. The third finding was wrong about its cause: the walk was authenticated
(8 sessions, `tree_ready` true, Explorer 10,430 chars), and what it graded as a
network failure was the designed boot 401 ? filtered from that list now and still
recorded in the raw one, which is the "reported, not fatal" distinction the file
always described. The walk also stopped at the first crashing panel, which is
why the map was never opened; it records the crash and carries on.

The panel is titled `Architecture map` (`frontend/src/workspace/catalogue.ts`),
matching the gate's table and the frame's `title`. An untitled drift between the
two is what made the gate report `panel_drift` in the first place.

**Placement.** `map` is in `PANELS` with `renderer: 'always'` (switching tabs
must not re-run the layout) and is deliberately absent from `DEFAULT_PRESET`:
reachable from the sidebar and the palette like graph/planning/notes, and 2.6 MB
is not first-boot work.

**Evidence.** `tests/test_floorplan.py` 56 passed (including real-node runs
against the vendored copy and a fixture repo); `tests/test_floorplan_inputs.py`
35 passed; `tests/test_map_panel.py` 14 passed; `tests/test_ui_smoke_verdict.py`
37 passed; `frontend/src/map.test.ts` 14 passed;
`frontend/src/workspace/catalogue.test.ts` 21 passed (its `REGISTERED` list is
the guard that a catalogue entry without a component cannot ship). On this repo
the map builds itself with `errors` 0, `warnings` 0 and `unassigned` 0 of 364
shown files, and the UI walk opens 22 of 22 panels with no crashed tab and no
`panel_drift`.

## R106 #460 — the compaction budget had to see the whole request

**Problem (measured, not inferred):** `ContextManager` budgeted *history*. Every request also carries the system instructions and the tool schemas, and nothing counted them — so the guard built to prevent provider context 400s (#337) could be blind to most of a small window. On a local `qwen3-8b` (`n_ctx` 24,576) the first tool-heavy turn sent **40,527 tokens** and died with `exceed_context_size_error` (exit 1, no fallback attempted). Instructions for that workdir measured **11,512 tokens** (45,962 chars, by the harness's own estimator); MCP servers (github, codegraph, chrome-devtools, zai-vision) were booted in that run, so their schemas rode the same request. The guard stayed silent: history alone sat under `compact_at` (19,660) while the request was 65% past the window. Real working room on 24k was ~3.5k tokens.

**Design:**
- `ContextManager` gains `reserved` (default `0`) and `reserve(overhead_tokens) -> int`; `available` = `model_limit - reserved`, collapsing to `1` when a reserve eats the window (maximally aggressive compaction beats a `0` budget, which would disable the guard). `reserved == 0` reproduces the pre-R106 behaviour exactly.
- **`model_limit` keeps meaning the window and never shrinks.** `HistoryManager.persist_actual_context` compares the provider's `input_tokens` — which include instructions and tools — against it, so shrinking it would corrupt the one truth meter we have. The budget is a separate concept; only compaction decisions read it.
- `usage()` measures `needs_compaction` against `available` and reports `usage_percent` as `(history + reserved) / window`, so the UI no longer understates how full the request is. `ContextStats` carries `reserved_tokens`.
- `mechanical_compact`'s keep window is a fraction of `available`, not of the window.
- `engine._assemble_agent` reserves `estimate_tokens(instructions)` after the instructions are final and before `context_capabilities` builds the guard (the guard closes over `cm`, so one reserve covers every request of the run) and emits a `CONTEXT_RESERVED` trace dict; a reserve that exceeds the window logs a warning, because no compaction can rescue that request. `run_pipeline._guard` reports `history_budget` vs `model_limit`, and its insufficient-compaction warning prints both.
- **Ordering, recorded rather than hidden:** `maybe_compact` runs in `_prepare_history`, before the instructions exist, so the run-start pass still measures the window. Reserving earlier would mean hoisting plugin/toolset construction above history prep; the per-request guard is the enforcing layer and it carries the reserve.

**Window/catalogue consistency (C):** a stale `models.context_limit` makes the harness budget for a window the server does not have, so the router preset (`.scratch/models.ini`, `ctx-size = 40960`), the config override (`context_limit = 40960`) and the served `n_ctx` must agree. Verified: server reports `n_ctx: 40960`; a **35,020-token** request returns HTTP 200 (the size class that 400'd at 24,576); VRAM 9,892/12,282 MiB; free RAM 2.94 GB; cold prefill 57 s at 35k. Preset `coder-7b` stays at 24k — never exercised at 40k on this box, recorded as open rather than assumed.

**Effect (real payload, this workdir):** window 40,960 → reserve 11,512 → budget 29,448, compacts at 23,558. Before the fix: budget 40,960, compacts at 32,768 — a request could reach 44,280 on a 40,960 window.

**Open, deliberately not closed here:** (1) tool schemas are still unmeasured and their size varies with which MCP servers boot, so a window sized for instructions alone can still overshoot; the configuration answer meanwhile is to run local with MCP off. (2) An `exceed_context_size_error` is recoverable — the provider reports `n_prompt_tokens` and `n_ctx`, so the same history trimmed would fit — yet today it kills the run; a retry-with-trim is the safety net for the unmeasured remainder.

**Gates:** `uv run pytest -q` 1692 passed / 1 skipped, `uv run ruff check src tests` clean, `uv run mypy` clean (86 source files).

## R106 #462 — the reserve had to count the tool schemas, and the fallback had to be reachable

**Problem (measured, not inferred).** R106 #460 charged `estimate_tokens(instructions)` and left "tool schemas are still unmeasured" open. That remainder is the dominant term. Trace `fGSCcONfEb0`, `local:qwen3-8b`, `n_ctx` 40,960, prompt `are you there and working`: history **3,586** tokens, `CONTEXT_RESERVED` overhead **9,921**, and the request went out at **45,291** — `exceed_context_size_error` 250 ms after `RUN_STARTED`. The balance (45,291 − 3,586 − ~10 ≈ **41,695**) is instructions **9,921** + roughly **31.8k of tool definitions**. The fixed cost alone exceeded the window before a single message of history, so no compaction could have rescued that run.

`ContextManager`'s own docstring already claimed the reserve covered "the system instructions, **and the tool schemas**" — the code did not. Divergence closed by making the code true rather than by softening the docstring.

The estimator is not at fault: measured estimate/actual 0.97 prose, 1.11 code, 1.09 markdown, 1.11 JSON schema.

**Second defect, same run: the configured fallback never ran.** `FallbackModel` is constructed in exactly one place, `Engine.build_model()`. `worker._resolve_model` resolves a `Model` instance and passes it into `Engine.run`; `_resolve_run_model` returned a caller-supplied model **bare**. Probe (`Engine.__new__`, `TestModel` in): out came the same `TestModel`, `isinstance(..., FallbackModel)` false. `tests/test_failover.py` only ever calls `build_model()` and passes the *wrapped* result in, so the suite is green while the production path has never once failed over.

**Design:**
- `src/codingdude/tooloverhead.py` — `tool_schema_tokens(toolsets, model, cm) -> ToolOverhead`, built on the seam pydantic-ai actually uses: `AbstractToolset.get_tools(RunContext)` returns the `Tool` objects whose `tool_def` (name, description, `parameters_json_schema`) is what goes on the wire. Measured against the **final** toolset list, after the error-feedback and operator-file wrappers, because those delegates see every inner tool. MCP toolsets are already entered and their tool list cached by `verify_mcp_toolsets`, so this costs no extra round trip; a toolset that cannot be enumerated contributes 0 and is returned in `failures` for the caller to log — never a silently short reserve, never a failed run.
- **Measured on this repo** (`.scratch/measure_reserve.py`, the real plugin toolset): **155 tools, 28,238 tokens**, instructions 4,781 — 33,019 of fixed cost on a 40,960 window, leaving **7,941** for the conversation. That is the number the failing run never charged (its own instruction set is larger, which is why the subtraction said ~31.8k).
- `engine._assemble_agent` reserves `instructions + tool schemas` and traces both halves plus the tool count in `CONTEXT_RESERVED`, so the next diagnosis reads the split instead of subtracting.
- `ContextManager.cannot_fit_any_history` — `reserved >= model_limit`: the request is illegal before a single message, so no compaction can help. **Deliberately not `compact_at * model_limit`**, which was the first attempt: that rule refused 33,019 on a 40,960 window — a configuration that works, with 7.9k of history — and the measurement caught it. The estimator overcounts (1.11x on JSON schemas, 0.97x on prose), so the comparison errs towards refusing rather than towards sending the doomed request.
- **Ordering fix — the reserve must exist before the history is budgeted.** The summarising `maybe_compact` call moved out of `_prepare_history` into `_assemble_agent`, immediately after the reserve is charged. It used to run with `reserved == 0`, i.e. it measured history against the *whole* window: on a 40,960 window that keeps ~32k of history next to ~33k of tool schemas and dies at the provider instead of compacting. R106's premise is "budget what is actually left", and what is left is not known until the fixed cost is charged. A post-compaction `CONTEXT_USAGE` now also reports `reserved_tokens`.
- `ContextWindowExceeded(CodingDudeError)` — raised instead of sending. The message carries instructions tokens, tool tokens, window, and the two levers (raise the window, trim the toolset #464). A provider 400 with a raw payload is replaced by a statement of what cannot fit; the worker's `_finish_run(exc=...)` already surfaces it as the run error.
- `_resolve_run_model` wraps a caller-supplied `Model` through `build_model(main=model)` — no new failover construction, one source of truth — and short-circuits when the model is already a `FallbackModel`. The vision override stays unwrapped and recorded: the text fallback is not known image-capable, so wrapping it would trade one failure for a worse one.
- **Window identity, the trap this opens:** `FallbackModel.model_name` is `fallback:<primary>,<fallback>`, which matches no catalogue entry and (with substring matching in `model_limit_for`) could budget the *fallback's* window for a request the primary serves. `operator_model_name` now unwraps to the model that answers first, and `_prepare_history` uses it for both the phase and normal branches. `PreparedRun.model_name` therefore stays the primary — the budget identity, not the wrapper's label.

**Effect:** the reserve is now the whole request (33,019 of fixed cost on a 40,960 window measured here) and the history is compacted against the 7,941 that is left. `local:qwen3-8b` at 40,960 cannot serve this toolset — it needs a bigger `n_ctx` or the #464 trim — and when the fixed cost fills the window outright the run is refused in assembly with the numbers, instead of dying at the provider 250 ms in.

**Left open deliberately:** (1) pre-flight failover — when the primary cannot fit, running the request on the configured fallback is the behaviour a user expects, but silently answering on a different model must be visible in the trace, so it is a decision, not a patch. (2) Retry-with-trim after a genuine `exceed_context_size_error` (the provider reports `n_prompt_tokens` and `n_ctx`, so the same history trimmed *would* fit) — the safety net for an estimate that is still low. (3) Calibrating the reserve against provider-reported `input_tokens` (measured overhead = actual − estimated history) so the number stops depending on the estimator at all. (4) #464, the toolset itself (repointed from #461, which is the ONE-SHOT
reviewer's trim, not the main run's tax - the two were conflated in four places
and #463's review separated them).

**Scope regression found by review, same ticket: the override was charged to every model.** `models.context_limit` is documented in `config.py` as the override *for the main model* — a local `n_ctx` — but `context_manager_for` passed it to `model_limit_for` for *every* model. An operator config with main `local:qwen3-8b`, fallback and vision `deepseek:deepseek-flash`, and `context_limit` 40,960 therefore charged the local window to a model whose catalogue entry is 128,000. Before this ticket that only made compaction needlessly aggressive; with the refusal above it became a hard failure — the guard turned a benign mis-sizing into "this cannot fit", never reached the provider, and never let the configured fallback answer. The refusal made a latent inconsistency load-bearing, which is why it is fixed here rather than filed.

- `context.known_model_limit(name) -> int | None` is the catalogue lookup split out of `model_limit_for`; `model_limit_for` keeps its behaviour (`None` → `DEFAULT_MODEL_LIMIT`), so every existing caller is unchanged.
- `run_pipeline.override_applies(configured_main, model_name)` decides whose window the override is. It applies when the model *is* the configured main model — compared after the provider prefix, because a resolved model reports `qwen3-8b` where config says `local:qwen3-8b` — or when the catalogue does not recognise the model at all (a custom endpoint, a scripted test model), since the override is then the only figure there is. A model the catalogue *does* recognise and that is not main keeps its own window.
- Known edge, accepted and recorded rather than patched: a per-run model selected by name that *is* in the catalogue (e.g. `zai:glm-5`) while main is something else no longer takes the override. That is intended — the override describes the main model's server, not the harness's ceiling.

**Verification (Windows, this session):** `uv run pytest -q tests/test_context_override_scope.py tests/test_context.py tests/test_context_reserve.py tests/test_tooloverhead.py tests/test_engine_context_guard.py tests/test_lifecycle.py tests/test_failover.py` → 51 passed (pre-#463 tree - the same seven files carry 53 once #463 added two tests to `test_context.py`; recorded rather than silently updated, because "51" was challenged as not reproducing and the difference is now explained: see the R106 #463 section). `uv run ruff check src tests` clean, `uv run mypy` clean (87 source files). Full gate `gates.bat` → 1713 passed, 1 skipped, exit 0. One earlier full run of the identical tree failed `tests/test_run_captured.py::test_run_captured_cancellation_kills_child`, which asserts a cancelled child dies within 0.3 s: it kills a real `time.sleep(30)` process, so the deadline is load-sensitive on Windows. The file passes in isolation (8 passed) and the rerun was green, and no line of this ticket is reachable from it — recorded as an observed flake, not a regression from #462.

## R106 #463 - the window is a fact about the model, not about the slot

**The inconsistency this closes.** `models.context_limit` is keyed by ROLE: `override_applies` charges it to whatever `main` currently resolves to (#462). Repointing `main` therefore inherited a number measured on a different server, and nothing could tell which model it described. Measured live this session: the strata server on loopback port 8080 advertises `context_length: 131072` for `inkling-2-mini-sq-10`, while the operator's config still carried `context_limit = 40960` written for a `qwen3-8b` on loopback port 9931, where nothing is listening. Two facts, one number, no provenance.

**Design - precedence, most specific fact first.**
1. `models.context_limits` - a per-model map: exact `provider:model` key, then the longest matching substring key (`context.explicit_model_limit`). The operator's explicit statement about *this* model, and the escape hatch when a server advertises more than you want to budget.
2. The endpoint probe - `context.prime_context_lengths` reads `GET {base_url}/models` for `context_length` / `max_model_len` / `context_window` / `meta.n_ctx`, falling back to llama.cpp's `GET /props` (`default_generation_settings.n_ctx`). Measured truth from the connection the run will actually use.
3. `models.context_limit` when `run_pipeline.override_applies` says it is this model's - the legacy role-scoped alias, now the fallback for what nothing could measure.
4. `context.known_model_limit` (the name table), then `DEFAULT_MODEL_LIMIT`.

Consequence, stated plainly: a successful probe now beats a stale override, so repointing `main` at a server that answers for itself cannot inherit the previous model's window. A config nobody touched behaves exactly as before, because a dead endpoint probes as None.

**Probe discipline.** The prime runs once per worker process - and a worker is one run, so the cache is per-run truth and a llama-server restarted with a different `--ctx-size` is believed on the next run instead of remembered across it. It runs inside `asyncio.to_thread` in `worker.run`, never on the event loop; it is loopback-only (`context._is_loopback`); and it is fail-open by contract - transport error, non-200, bad JSON or a window-less entry all yield None and the ladder falls through. `model_limit_for` itself stays pure and synchronous: by then the probe is a dict lookup.

**Switchover trim (the "auto-trim after switch" requirement).** `HistoryManager.maybe_compact` is target-driven now. After the reserve, history must land under `compact_at` of `available`; the pass re-measures after each round, allows one retry (two summary rounds maximum), then hands the remainder to the LLM-free `mechanical_compact`. The summariser is `RunServices.extraction_model` when configured, falling back to the run's own model - a switch *to* a small local model is exactly when that model is least able to digest the history it must shed. Every pass emits `CONTEXT_TRIMMED` with before/after tokens, window, history budget, model and `fits` - emitted even when nothing changed, because a history the ladder cannot reclaim has to be visible rather than look like a fit.

**One truncation policy.** `mechanical_compact` truncated with `content[:max_part_chars]`, head only, while the harness band truncates with `TruncationStrategy.head_tail`. pytest, mypy and ruff report at the END of their output, so the reclamation pass was deleting the very evidence it exists to preserve. Both are head+tail now (`context.head_tail`, public since R107 - it was `_head_tail`). Sibling found in the same sweep: assistant text was never reclaimed at all - only `tool-return` parts were - so a history whose bulk was narration overflowed with the guard silent. Old prose becomes `ASSISTANT_STUB`; the recent messages keep their text verbatim.

**Name shape, the defect the review caught (and my own proof hid).** Everything above compares a model NAME, and there are two shapes of it: config and the probe cache speak `provider:model` (`local:inkling-2-mini-sq-10`) while `context_manager_for` is handed the resolved model's `model_name`, which is bare (`inkling-2-mini-sq-10`) - the same asymmetry `override_applies` normalises for. The first cut compared the full key against the bare name and read the probe cache with an exact dict get, so both the operator map and the probe were inert at the one seam that matters: a stale `context_limit` stayed in charge of a 131,072 server, which is the failure this ticket exists to prevent. My live proof passed anyway because it called `model_limit_for` with the *configured* name - the test exercised the value, not the seam. Fixed with one matcher (`context._match_window`) that compares BOTH sides on their bare form: exact bare match first, then the longest key that is a substring of the bare name (`qwen3-8b` matches `local:qwen3-8b`, and `qwen3-8b` inside `fallback:qwen3-8b,deepseek-flash`), longest key still winning. `test_the_run_seam_passes_a_bare_name_and_still_resolves_the_window` is the regression test, and the live probe now asserts both shapes.

**A colon INSIDE the model id defeats the bare-name rule (found configuring gemma 4 12B on the magnitude framework).** `bare_model_name` strips the first `provider:` segment, which assumes the remainder has none. The magnitude framework's ids carry one (`magnitude:hf:unsloth/gemma-4-12B-it-qat-GGUF/gemma-4-12B-it-qat-UD-Q4_K_XL.gguf`), so the resolved bare `hf:unsloth/...` lost its `hf:` segment and matched no key: the boot probe measured 262,144 but `model_limit_for` answered 128,000 - the probe inert, exactly the failure #463 exists to prevent, this time from the id's shape rather than the prefixes. Fixed with `context.same_model(a, b)`: equal when, lowercased, they are identical or one is the other behind a single `provider:` segment - the substring rule is untouched. `override_applies` compares names too and now calls the same predicate instead of comparing two bare forms, so both seams answer "is this the same model?" one way. Regression tests: `test_a_colon_bearing_model_id_still_resolves_its_probed_window`, `test_override_applies_to_a_colon_bearing_main_model`, `test_same_model_matches_behind_one_provider_segment_only`.

**Not adopted, with the measurement that decided it.** LLMLingua-2 (extractive token classification) was evaluated as a compression rung. It fits prose, but ~81% of this workdir's measured per-run tax is tool schemas plus structured instruction blocks - paths, ids, rules - where dropping tokens breaks the artifact, and its headline ratios come from long natural-language documents, not stateful agent history. Recorded as a candidate policy for a replay benchmark over stored sessions, not a dependency.

**Verification (this session, Windows).** `uv run pytest -q tests/test_context.py tests/test_context_limits.py tests/test_switchover_trim.py tests/test_context_capabilities.py tests/test_context_override_scope.py tests/test_context_reserve.py tests/test_engine_context_guard.py tests/test_failover.py` -> 83 passed (before the review fix added three more to the limits file). Full suite `uv run pytest -q` -> 1751 passed, 1 skipped, exit 0. `uv run ruff check src tests` -> All checks passed! `uv run mypy` -> Success: no issues found in 87 source files. Live: the probe measured 131,072 from the loopback strata server on port 8080 and the resolved window was 131,072 *with the stale 40,960 override still present in the file*, for both the configured and the resolved bare name, and the local model served a real turn (4,647 prompt + 600 completion tokens) - the assertion lives in the run, not in this prose. The operator's live config was not edited: the proof ran under a scratch `CODEDUDE_HOME`.

**Two-axis review, five findings, all closed before the push.**
1. **The `#461` pointer was wrong in five places** - `errors.py`'s refusal message, three `code-design.md` lines, and the one test that *pinned* the string. #461 is the ONE-SHOT reviewer's trim (its option 1); it cannot reduce the main run's ~30k schema tax, so following the run error led to a ticket that could not fix it. The lever now has its own owner, **#464** (MCP schemas loaded on demand = 21,228 of the 30,358), every pointer names it, and #462's body carries the correction. The sibling sweep is what found the fifth site: a test asserting `'#461' in message` is a pointer nothing else greps for.
2. **One behaviour, two implementations.** The bare-name normalisation was written twice in this diff - `context._bare` and a local `bare()` inside `run_pipeline.override_applies`. Now one public `context.bare_model_name`, called from `_match_window`, `model_limit_for` and `override_applies`, so the two seams cannot drift into two answers to "which model is this?".
3. **`_head_tail` could silently stop truncating.** `text[-(limit - head):]` with `tail_ratio=0.0` computes `text[-0:]`, which is the WHOLE string: the helper returned the input plus the marker, i.e. the one thing it exists to prevent, from an argument. The tail is clamped to at least one char and `test_head_tail_stays_bounded_at_the_ratio_extremes` pins both extremes (the parameter is currently only called with the 0.5 default - a latent defect, not a live one, fixed where it lives).
4. **`tests/test_failover.py` ended with a blank line** - `git diff --check` was failing on the diff, so the pre-push hygiene gate was red for a cosmetic reason.
5. **No other findings on either axis.** Standards: no silent catches introduced (the one `except Exception` is the documented fail-open toolset walk, logged by the caller), no placeholders, types complete, comments state measurements rather than intentions. Spec: the three requirements - per-model windows, a measured window, and a trim that targets a smaller model - are each pinned by a test through the seam the run uses, not through the helper.

**Verification after the review fixes.** Targeted set (`tests/test_context.py tests/test_context_limits.py tests/test_switchover_trim.py tests/test_context_override_scope.py tests/test_failover.py`) -> 76 passed; `tests/test_context_reserve.py tests/test_context.py` -> 29 passed; `uv run ruff check src tests` -> All checks passed; `uv run mypy` -> Success: no issues found in 87 source files. The first full-suite run after the repoint failed exactly one test - the `#461` assertion above - which is finding 1 caught by the gate rather than by reading. Final tree: `uv run pytest -q` -> 1751 passed, 1 skipped, 1 failed in 804.93s, and the failure is the known load-sensitive `tests/test_run_captured.py::test_run_captured_timeout_kills_grandchild_tree`, which passes 8/8 in isolation (11.31s, exit 0) on the same tree; nothing in this diff touches `run_captured` or process trees.

**Left open deliberately.** (1) Only loopback endpoints are probed; a remote OpenAI-compatible server falls back to the name table. (2) Retry-with-trim after a genuine `exceed_context_size_error` is still missing - the provider reports `n_prompt_tokens` and `n_ctx`, and `CONTEXT_TRIMMED`'s `fits: false` is exactly the signal it would key off; #462 recorded the same gap. (3) The end-to-end worker run against the 131k server is not proven here: the running server holds pre-#463 code and restarting it is the operator's call, not the agent's.

## R106 #465 - the chars proxy was a second trigger nobody chose

**The inconsistency this closes.** `Engine(compaction_threshold=80_000)` charged a *character* count against the session history and summarised when it crossed, `or`-ed into `HistoryManager.maybe_compact`'s target guard. It was unreachable from config: `worker.py` and `cli.py` both construct `Engine` without the argument, so the default was the only value it ever had. 80,000 chars is ~20,000 tokens (the same 4-chars-per-token estimate the reserve uses), which on a 131,072-token window is 15% of the window and fires on the second turn at this repo's session sizes. The result is one LLM round plus the detail loss of a summary, paid 3.8x earlier than the token guard asks - and, worse, the proxy made the real guard unreadable: the first #463 switchover harness trimmed on the *control* run, where no window changed, and made "no trim when nothing changed" look broken. Two triggers answered one question, and the wrong one answered first.

**Decision: delete the proxy, keep one trigger.** The per-request `ContextManager` is the only trigger, because it is the only object that knows the model's window (`model_limit`), the run's fixed cost (`reserved`: instructions + tool schemas) and therefore the history room actually left (`available`). A chars figure knows none of those three, so it cannot be the thing that decides when to reclaim.

- `engine.Engine.__init__` loses the `compaction_threshold` parameter and its attribute; `HistoryManager(self._services)` is constructed with services only.
- `run_pipeline.HistoryManager.__init__` loses the parameter; `maybe_compact(..., cm: ContextManager, ...)` now *requires* `cm` instead of defaulting to `None`. Every caller already passed one (`engine._assemble_agent` passes `prepared.cm`), so the signature tells the truth rather than adding a constraint. The `cm is None` branches in `_summarise_round` and in the trace record went with it.
- The `over_chars` computation - and the `encode_messages` import it alone needed inside that method - is deleted. `mechanical_compact` stays where it was: the LLM-free floor of the ladder, always run after the summary rounds.
- `CONTEXT_TRIMMED` is now emitted on every trimmed call. The old condition was `changed_any or over_tokens`; with the proxy gone, reaching the trace at all means the token target was crossed, so a history the ladder cannot reclaim still reports `fits: false` instead of reading as "it fitted".

**Tests deleted with the feature, and why that is not lost coverage.** `tests/test_lifecycle.py::test_compaction_replaces_old_history_past_threshold` (threshold=100) and `tests/test_switchover_trim.py::test_an_unpriced_run_still_trims` (threshold=1000, `cm=None`) existed only to pin the chars path - the second says so in its own docstring. The token path stays pinned by `test_compaction_triggers_on_token_limit_from_config` (real run, configured window) and the five `test_switchover_trim.py` cases (target-driven ladder, summariser choice, unreclaimable history, fits-left-alone, switchover landing).

**Verification (Windows, this session).** `uv run pytest -q tests/test_switchover_trim.py tests/test_lifecycle.py` -> 8 passed in 8.16s. `uv run ruff check src tests` -> All checks passed. `uv run mypy` -> Success: no issues found in 87 source files. Full suite `uv run pytest -q` -> 1750 passed, 1 skipped in 1021.56s (exit 0; 1751 before this change, less the two char-path tests). End-to-end on the live local server (port 8080, `inkling-2-mini-sq-10`, probed window 131,072), same production seam as #463, `EXIT=0`:

- run 1, control (no window change): **0** `CONTEXT_TRIMMED` events. Before this ticket the identical run trimmed on the 80k-char proxy - this is the regression proof, not a re-run.
- run 2, switch to a pinned 65,536 window: **1** trim, `before_tokens 34,510 -> after_tokens 10,214`, `window 65536`, `fits: true`, run completed ('switched'). The summariser ran on the extraction slot, then the mechanical pass landed it.
- run 3, switch back to the full window: **0** trims; the trimmed history fits the larger window unchanged.
- `RESULT {"control_trims": 0, "switch_trims": 1, "pin": 65536, "tax": 24765, "windows": [65536], "fits": [true], "switch_back_trims": 0, "verdict": "PASS"}`.

**One measured inconsistency this surfaced, deliberately not fixed here.** The "fixed" per-request tax is not fixed. Two consecutive runs of this commit reported `CONTEXT_RESERVED` overhead **35,284** tokens (159 tools) and **24,765** tokens (instructions 6,363 + tool schemas 18,402, 114 tools). The difference is which MCP servers answered inside their boot window; a server that fails to boot is reported to the model by `mcp_status_block` and simply stops contributing schemas. The reserve is right per run - it measures what this run actually ships - while any statement of "the tax is N" is only true of one boot. That variance is #464's subject (MCP schemas loaded on demand), not this ticket's.

## R106 #466/#467/#461/#464 - the closing four: recover, size, bound, defer

Four gaps were left open by #462/#463/#465, and each one closed the same way:
measure what the failing path actually does before writing the fix. Two of the
four diagnoses in the tickets were **wrong**, and only the measurement showed it.

**#466 - retry-with-trim (new).** The guard's `CONTEXT_RESERVED` is an estimate
(measured 0.97-1.11 bias, and far worse in the overflow case), so an estimate
that comes out low used to end the run at the provider even though the provider
had just said how much to remove. `errors.context_overflow_from` recognises an
overflow from **either** route, because the type alone is not enough: pydantic-ai
raises `ModelContextWindowExceededError` only for the phrasings it knows, and the
local server used for the proof words it differently - observed verbatim, HTTP
400, `request exceeds the context window: prompt (153021 tokens) leaves no room
to answer in the context (131072); requests are never truncated`, which
pydantic-ai classifies as a plain `ModelRequestRejectedError`. The detector
therefore matches provider text for a `ModelAPIError` only (a tool's own message
about a context window is not a rejection) and parses the two numbers when they
are present.

`Engine._trim_after_overflow` then trims **mechanically only** (`force=True` skips
`needs_compaction`: after a rejection "it fits" is exactly the answer that cannot
be trusted) and gives `_run_agent` exactly one retry. The target is computed in
the provider's units, not ours: `bias = reported_prompt / estimated_history`
turns the reported prompt back into estimator units, so the budget kept is the
one the provider will accept. The bias is symmetric inside a 0.25-4 band, and
the target window is the smaller of our configuration and the provider's own
report - both corrections were measured in, see the section below. One
retry, never a loop - a second identical refusal means the trim cannot make it
fit, and repeating it would spend money on a request already refused. `None` from
the seam (nothing reclaimable - e.g. the bulk is a single user prompt, which the
pass never touches) re-raises the original error rather than resending it.

**#467 - mid-run failover.** #463 sized the run's `ContextManager` from the model
that answers *first* (`operator_model_name` deliberately unwraps a `FallbackModel`).
That is right for the primary and wrong the moment the fallback answers with a
smaller window: the guard kept measuring against the larger one. `run_pipeline.failover_names(resolved)`
is the complementary question - which windows can this run end up on - and
`context_manager_for(services, name, chain=...)` takes the **minimum**. With no
chain the number is exactly the primary's (byte-compatible with the common
single-model case); a *larger* fallback buys no headroom on the primary.
`ContextManager.windows` records the pair(s) and `CONTEXT_RESERVED` gains
`failover_windows` only when there is a chain, so the number the run compacted
against is explainable from the trace alone.

**#461 - corrected diagnosis, then the real fix.** The ticket blamed tool-schema
overhead and named four MCP servers. **Measured and wrong:** `_review_impl`
builds `build_toolset(workdir, read_only=True)`, which registers exactly four
functions, and the static request is ~2,777 tokens (persona 579 chars, directives
capped 2,000, diff capped 8,000, four tool schemas 133). The overflow was **tool
returns**: `tools.MAX_READ_BYTES` is 256 KB, so one `read_file` may deliver ~64k
tokens in a single return, and one-shot agents carried *no* context accounting at
all (`one_shot_capabilities` is caching only). 47,224 - 2,777 ~ 44,447 tokens
~ 178 KB of file text: one or two large returns, not schemas. Reproduced as a
test first: the old wiring fails at **65,612** prompt tokens against a 4,096
window, and passes once the reviewer carries what the main run already has -
`one_shot_context_manager` (the #463 per-model table, charged with the reviewer's
own fixed cost) plus `context_capabilities(cm, per_request=True)`, which brings
the mechanical guard *and* the bounded tool output, reused rather than copied.
The evaluator has the identical shape (one-shot, read-only repo surface,
caching-only capabilities) so it took the same two lines - that is the sibling
sweep, not scope creep.

**#464 - deferred MCP schemas.** Measured live through the same seam the reserve
uses: 80 MCP tools cost **21,228** estimated tokens on every request, whether or
not the run touched MCP. pydantic-ai 2.68 already ships the mechanism
(`DeferredLoadingToolset` + the auto-injected `ToolSearch` capability), so this
is adoption: `plugins.build_all` wraps each healthy MCP toolset (behind
`models.defer_mcp_tools`, default on), and `tooloverhead.tool_schema_tokens`
stops charging a `defer_loading=True` definition, because it is not on the wire
until revealed - without that rule the reserve would keep charging exactly the
tax the deferral removes and the saving would be invisible where it matters.
Measured after: the same 80 tools charge **0** tokens (`deferred_count` 80),
total tool tokens fall from 28,990 to ~7.8k. The load-bearing assumption was
proven rather than assumed - a scripted model calls `search_tools`, is offered
the hidden tool, calls it, and completes - because if discovery did not work the
deferral would silently remove MCP from the run instead of trading tax for a step.
`CONTEXT_RESERVED` gains `deferred_tool_count` when anything is held back.

**Consistency swept with the change.** The manual documented `compact_per_request`
but never `context_limits` (#463), so both it and `defer_mcp_tools` now have rows
plus a `Context windows` section stating the resolution order (explicit map ->
loopback probe -> role-scoped legacy override -> name table -> default) and that
a failover chain budgets the smaller window. Two MCP tests encoded the pre-#464
contract (a tool callable without discovery) and now pin both branches of the
switch instead - one exercises discovery, one sets `defer_mcp_tools = false`,
which is what that escape hatch is for.

**Verification (this session).** `uv run pytest -q` -> **1771 passed, 1 skipped**
(exit 0, 747.98s). `uv run ruff check src tests` -> All checks passed.
`uv run mypy` -> Success: no issues found in 87 source files. Red proofs, not
assertions: the reviewer test fails at 65,612 prompt tokens with the protections
removed; the overflow detector is pinned on the verbatim server body; the
deferral measurement is before/after on the same 80 tools.



## R106 #466 again - the retry was unreachable, and the trim over-cut

`CONTEXT_RETRY` was proven by unit tests and by an e2e of the seam it calls, and
was still wrong in production: four defects in a row, each visible only because
the previous one was cleared. Measured on the live local server (131,072 window)
through a proxy that replays the provider's own recorded 400 once.

**Defect 1 - the fallback ate the refusal.** With the configured chain armed (the
resolved model reports as `fallback:inkling-2-mini-sq-10,deepseek-flash`), the
injected 400 produced a **completed** run: one local request, `CONTEXT_RETRY`
**0**, and the answer came from `deepseek-flash` in the cloud. pydantic-ai's
`FallbackModel` defaults to `fallback_on=Exception`, so an overflow was a failover
trigger rather than a trim trigger: the engine's handler never saw the error and
the run escalated to a remote paid model instead of shedding context.
`build_model` now passes `fallback_on=_failover_on`, which excludes exactly one
thing - `context_overflow_from(exc) is not None` - so the refusal stays on the
model that made it and reaches `_trim_after_overflow`. A second refusal then
stands, which is the one-retry contract the seam already had.

**Defect 2 - the target was our pin, not the provider's window.**
`_trim_after_overflow` computed `target_total = 0.7 * cm.model_limit`. With a
`context_limits` pin of 350,000 over a server that refused at 131,072, the plan
was to trim to 245,000 - which "fit" as far as the estimator was concerned, so
`mechanical_compact` cleared **nothing**, the seam returned `None` and the
refusal stood. The provider has just said no at ITS number; that number is the
only target true for both sides. `window = min(cm.model_limit, overflow.window)`
when the report carries one, and `CONTEXT_RETRY` now records the chosen
`target_window` next to `provider_window` so the difference is visible.

**Defect 3 - the bias only ever inflated.** `bias = max(1.0, reported / estimated)`
assumed the estimator undercounts. Measured the other way round: estimated
**174,138** against a reported **153,021** (bias 0.81). Clamped to 1 the trim
overshoots by exactly the error, which is the wrong direction to be wrong in when
what is being computed is "how much may I keep". The band is now 0.25-4, both
directions.

**Defect 4 - a fixed cap is a lie about the budget.** `mechanical_compact` cut any
oversized tool return to 8,000 characters. On the retry's real shape (one 650k-char
tool return, ~82k-token keep budget) that turned a 174,138-token history into a
**2,045**-token one: 97% of the room the trim was allowed to keep, discarded for
nothing. `max_part_chars=None` now means "what the budget allows" - `_part_cap`
splits what is left after every other message between the oversized parts, floor
`DEFAULT_PART_CHARS` - and the two pre-request call sites pass `DEFAULT_PART_CHARS`
explicitly to keep the guard's bounded per-part cost: there the estimate is
trustworthy and a tight per-part cap is the point, in the retry it is neither.

**Measured after (e2e, proxy replaying the recorded body once, chain armed).**
`752,337` bytes refused -> `CONTEXT_RETRY` with `target_window 131072` (the
provider's, not the 350,000 pin), `estimate_bias 0.81`, `keep_fraction 0.291`,
`cleared_parts 1`, `estimated_after 98,455` -> retry `449,612` bytes **accepted by
the real server**, run completes `recovered`, exit 0. The same script before these
fixes gave 63,971 bytes (over-cut) with the chain dropped, and no retry at all
with the chain armed.

**Verification (this session).** `uv run pytest -q` -> **1778 passed, 1 skipped**
(exit 0, 946.06s); three `tests/test_server.py` worker-timeout tests failed in that
full run and pass in isolation and as a whole file (40 passed) - load-sensitive,
untouched by this diff, recorded rather than hidden. `uv run ruff check src tests`
-> All checks passed. `uv run mypy` -> Success: no issues found in 87 source files.
New tests: an overflow is not a failover trigger (with the default predicate as the
control that reproduces the swallowing), the target window is the provider's, the
bias is allowed below 1, the part cap follows the budget and keeps the tail, and
the cap's split between several oversized returns.

**Review round after the push.** Seven findings on the standards axis, six fixed
here: `_trim_after_overflow` typed (`PreparedRun`, `Exception` - it was the one
method with non-trivial arithmetic mypy could not check at its seam); the bias
band became `_OVERFLOW_BIAS_MIN`/`_MAX` instead of inline literals; the
`DEFAULT_PART_CHARS` comment no longer claims the cap grows when the two guard
call sites pin it; the measured refusal body lives once in `tests/helpers.py`
instead of twice under two names; the split arithmetic gained the n>1 case it
never reached; and three bare `8000`s became the constant they mean. The seventh
(both harness files monkeypatch `HistoryManager.load`/`persist` and stand in a
private `_Prepared` for `PreparedRun`) is recorded, not fixed: it predates this
commit, and the e2e exercises the real ones against a real database.

**Honest limit.** The trim still cannot rescue a history whose bulk is user prompts
or a fixed cost that alone exceeds the window; `None` from the seam stands the
original error, and the cloud escalation the fallback used to perform silently is
now a failure the operator sees.
### CI caught a fifth: an armed fallback ate the error, and the resume with it

The push went red on three `tests/test_server.py` worker tests that pass in
isolation. Reproduced in five minutes by pairing files: `uv run pytest
tests/test_config_api.py tests/test_server.py -q` -> 3 failed, 56 passed, and
green after the fix (59 passed). The mechanism, not the test, was the finding.

An earlier config test writes provider secrets into its tmp home, and
`apply_provider_keys` mirrors them into the process environment, so by the time
`test_server.py` runs the configured fallback is constructible. The chain is
then armed around every scripted test model, and each failure arrives as
`FallbackExceptionGroup: All models from FallbackModel failed (2 sub-exceptions)`.
Two consequences, both operator-visible:

- the `RUN_ERROR` message stopped naming the cause - a model-request timeout and
  a tool-origin "command timed out after 300s" both arrived as that summary;
- `_is_transport_timeout` matched the model-request wording, so the #305 single
  auto-resume stopped recognising a transport timeout at all (`AUTO_RESUMED`
  0 where 1 was required).

`worker._root_causes` flattens a chain (recursively, via `exceptions`), and both
consumers ask it: `_error_text` joins the distinct causes in chain order for the
terminal event, and the resume predicate asks every member. `tests/test_server.py`'s
fixture now drops `ZAI_API_KEY`/`DEEPSEEK_API_KEY` so a leaked key cannot arm a
chain in a file whose models are all scripted - the root leak (two config test
files setting `CODEDUDE_HOME` and provider keys into the process environment
without cleanup) stays open as a test-hygiene ticket, because fixing it means
threading `monkeypatch` through ~20 call sites in files this PR does not touch.

[probe: uv run pytest tests/test_config_api.py tests/test_server.py -q -> 59
passed in 297.64s after the fix, 3 failed before it]

## R107 - memories never disappear: a background compactor and a recall skill (design)

Design record, not an implementation note: tech design #9, ADRs #205/#206/#207.

**Problem (measured on a live session: 98 messages, ~72k est tokens).**
`mechanical_compact` fires on every request and reclaims ~0-1k tokens: the
only parts it may touch (`tool-return`, old `text`) are already exhausted, and
the bulk of the history is `thinking` (27k, 37%), `tool-return` (21k, 29%) and
`user-prompt` (19k, 26%) - thinking and user prompts are never touched. A
cleared part is a dead stub (`CLEARED_STUB` / `ASSISTANT_STUB`, `context.py`);
the original is unrecoverable.

Two seams keep the design out of the obvious places:

- the worker's post-run tail (`engine.py:1297`) is drained before the next
  prompt is assembled (`_drain_pending_post_run`, `engine.py:633`) - it blocks,
  so a compactor that must not slow the user cannot ride it;
- the worker is a per-run `subprocess.Popen` (`server.py:789`) - a task inside
  it dies with the run.

**Design.**

- `memory_archive` table: `source` ('history' | 'memory'), `session_id`,
  `workdir`, `kind`, `subject`, `digest` (machine-readable compressed form),
  `original` (human-readable, immutable, never deleted), `tokens_before` /
  `tokens_after`, `created_at`, `compacted_at`.
- `MemoryArchiveStore` (sibling of `MemoryStore`, `memory.py`) with `add` /
  `pending` / `search` / `open` and **no delete method** - the retention
  invariant is the type, not a convention.
- `MemoryCompactor` - one seam over both sources: a history part or a `memory`
  row becomes `(subject, digest)`; a history part is then replaced by a stub
  carrying the archive id, so the reference survives `replace_messages`
  renumbering `seq`.
- `_run_memory_compactor` - a server-side always-on loop, the shape of
  `_run_janitor` (`server.py:512` startup). Newest first, bounded batch per
  sweep; only sessions with no in-flight run; compare-and-set on the payload;
  a lost race retries.
- `build_archive_toolset` plus a `memory-recall` skill: `recall(query)` returns
  digests, `open_archive(id)` the original. The skill blurb is constant size
  and never enumerates memories - the rejected alternative (an injected subject
  index) grows with the archive and is the tax being fixed.

**Deliberately left open:** retention (the archive grows without bound by
design), an LLM-summarised digest (the default is deterministic and LLM-free),
semantic recall over the archive (keyword first; the same store can take an
embedding later).

**Not implemented here:** the design and its tickets only (R107 #468-#471).

**As built (R107-2..4)** - what the implementation settled that the design did
not:

- `context.head_tail` is public (renamed from `_head_tail`, one rename, one
  call site). The digest is that same head+tail policy: one truncator in the
  codebase, so a digest and a truncated tool return cannot disagree about what
  "keep both ends" means.
- `MemoryArchiveStore` gained `stage` (the same INSERT, no commit) and
  `archive_id_for(source, source_ref)`. The CAS needs the archive row and the
  live stub in ONE transaction, so `add` is now `stage` + commit; and a part
  re-persisted verbatim by a worker writing its in-memory history back is
  re-stubbed with the id it already has instead of violating
  `UNIQUE (source, source_ref)`.
- Stub text: `[archived #<id>: <kind>, <chars> chars - open_archive(<id>)]`. A
  stubbed `thinking` part also drops `signature` / `provider_details` - they
  authenticate the text they were issued for, and sending a signature over
  text it never signed is a provider error, not a saving.
- Numbers: `VERBATIM_MESSAGES = 10` (the tail a session keeps verbatim),
  `SCAN_MESSAGES = 200`, `MIN_COMPACT_CHARS = 200` (below it the stub plus the
  id costs about what it replaced), `DIGEST_CHARS = 400`, `SUBJECT_CHARS = 80`,
  loop cadence 60 s with a 20-part batch.
- The idle-session guard is the `runs` table, not process memory: a session is
  skipped while any run for it is `status = 'running'`.
- Both sources share one CAS rule, and each states it in the form its data
  allows: history compares-and-sets the `messages.payload` it is rewriting;
  a `memory` row is not rewritten at all, so the assert is a no-op
  `UPDATE memory SET content = ? WHERE id = ? AND content = ?` - an UPDATE
  rather than a SELECT because only DML begins the write transaction that
  makes the assert atomic. `pending()` excludes blank rows: `stage` refuses
  one, and a refusal among the newest rows would stall the backlog behind it.
- Provenance: `MEMORY_ARCHIVED` trace line per archived history part, appended
  to the session's own trace file (no new artefact, no run id to invent);
  `MEMORY_COMPACTED` is the loop's per-sweep log line.
- The recall skill ships in `.codingdude-seed/skills/memory-recall/SKILL.md`,
  so `seed.py` backfills it into existing homes on the next seed run.

### R109 #476 - archive recall reads an FTS5 index, not the whole table

`memory_archive` already holds thousands of rows (4,281 on the live home) and
`MemoryArchiveStore.search` loaded every one of them for each `recall`.
Measured on a copy of that archive: 42-63 ms per query.

`memory_archive_fts` is an external-content FTS5 table over `subject` and
`digest` - `original` was not indexed here; R110 (#475) widened the index to
cover it, see the `#475` section below - kept in step by insert/update/delete
triggers, so every write through `stage` reaches it. Rows archived before it
existed are indexed once on connect by `_index_memory_archive`. That guard
counts the index's own `memory_archive_fts_docsize` shadow table, because an
external-content FTS table answers a SELECT from the content table: counting
the virtual table measured the archive, not the index (an unbuilt index
counted 4,281 and matched nothing).

Each query term enters the MATCH expression as a quoted word prefix
(`"term"*`) after its punctuation is stripped, so a free-text query cannot be
FTS5 syntax and a plural still matches. The ranking (hit count, then recency)
and the kind/workdir scope rules are unchanged - the index replaces the
candidate scan only. After the change: 1.5-10.5 ms per query on the same rows.

[probe: python bench over a copy of the live archive -> 'compaction' 52.4 ms
before, 1.9 ms after]
[probe: 8-query comparison of the old scan vs the indexed search -> 7 of 8
top-10 id lists identical; the eighth loses one word-middle match ('unindexed'
for 'index')]

## R108 #472 - per-model thinking depth: clamp `thinking` to what the model accepts

**Problem.** The unified `thinking` setting reached only the models
`supports_thinking` recognised (ZAI GLM, DeepSeek). A local OpenAI-compatible
model silently got nothing, so `thinking = "medium"` in config was inert and the
server's own default decided depth - for gemma 4 12B on the magnitude framework
that default is high.

**Design.** Two halves, both in existing seams.
- `config._LOCAL_REASONING_EFFORTS`: a name-substring table of accepted
  `reasoning_effort` levels (longest key wins). `local_reasoning_efforts(name)`
  answers the set or None; the entry IS the declaration that the model takes a
  reasoning effort at all.
- `engine._model_from_name`: when the model has a declared set, its OpenAI
  profile pins `openai_reasoning_efforts` and `supports_thinking: True`. Pinning
  is what makes pydantic-ai clamp (`resolve_openai_thinking_effort`) instead of
  sending a level the model would 400 on; `supports_thinking: True` is what lets
  the setting reach the request at all.
- `run_pipeline.supports_thinking` also consults `local_reasoning_efforts`, so a
  declared local model is recognised without being named in `_THINKING_PROVIDERS`.

**Entries.** `bonsai` -> {low, medium, xhigh} (Bonsai rejects high/minimal/off).
`gemma-4-12b` -> {none, high}: the magnitude framework advertises exactly that
pair for both gemma 4 12B variants (`reasoning.supported_efforts`), default
high, not mandatory. `medium` is accepted by the server but behaves like high,
so the advertised pair is the honest pin: every level above `off` clamps to
high, and `thinking = "off"` reaches the wire as `reasoning_effort = "none"`.

**Verified on the wire (this session, magnitude :10100).** `thinking = "medium"`
-> request body carries `"reasoning_effort": "high"`, response has a
ThinkingPart, 167 output tokens; `thinking = False` -> `"reasoning_effort":
"none"`, no ThinkingPart, 10 output tokens. Request keys captured from the
client: `max_completion_tokens`, `messages`, `model`, `reasoning_effort`,
`stream` - nothing the endpoint rejects. Measurements of the model itself are in
the local-model-capabilities reference document.

## #474 - the guard counted thinking and could never reclaim it

**Problem (measured).** The run that died at 2026-12-21T04:41:12Z with
`Model token limit (65536) exceeded before any response was generated` never
overflowed a window - it ran out of completion budget on a near-full context.
Its own trace shows the cause: `CONTEXT_COMPACTED cleared=59 before 122,245
after 122,248`. Fifty-nine parts cleared, three tokens reclaimed, a request
that still sat 12k over the 110,160 history budget.

Composition of that session's history, through the harness's own estimator:
thinking 56,992 / user-prompt 24,524 / tool-return 17,970 / tool-call 4,281
(103,767 total). Older than the keep window: thinking 49,170, user-prompt
24,462, tool-return 312, tool-call 1,036 - and `mechanical_compact` had
branches for `text` and `tool-return` only. `ContextManager.message_tokens`
counts a thinking part in the budget but nothing could ever take it back out,
so the budget was unreachable: 66% of the eligible pool was the one part kind
the walk skipped.

**Design.** Two narrow changes, no new seam.
- `context.mechanical_compact`: a `thinking` branch, same rule as assistant
  text - only parts older than the keep window, and only unsigned ones
  (Anthropic, Bedrock and Google validate a signature against the text, so
  rewriting signed thinking invalidates the replay). Content becomes
  `THINKING_STUB`; the part itself survives, so message shape is unchanged.
- `run_pipeline.BoundMaxTokens`: a capability whose `prepare_model_request`
  clamps `max_tokens` to `model_limit - reserved - estimated_history`. The
  default 65,536 asked for as much completion as the whole window held; when
  the room is smaller than that, the model spends it thinking, stops on
  `length` with nothing to say, and pydantic-ai raises
  `OutputTokenLimitExceeded` naming a number the operator never set. Floor of
  1,024 so a clamped budget never becomes zero, and fail-open like the other
  context guards. `prepare_model_request` is the documented seam for it: once
  per attempt, after the serving model is known, request-scoped and not
  persisted.

**Evidence.** The failing session's own history through `mechanical_compact`,
before 113,740 tokens against a 110,160 budget, after 64,867 - 54 parts
cleared, 48,873 reclaimed, fits the budget. tests/test_context.py: 31 passed
(two new). tests/test_context_capabilities.py: 10 passed (three new).
Context/caps set: 97 passed.

## #477 - the valve never reached user prompts, so `max_tokens` clamped to 1024

**Problem (measured).** The reported failure is `Model token limit (1024)
exceeded before any response was generated` - one rung below #474. Session
2bec7ce1, run DvHGOGTdiZo, trace 08:15:43Z-08:16:36Z:

    CONTEXT_COMPACTED    cleared=384 before_tokens=107354 after_tokens=107356
    CONTEXT_MAX_TOKENS   requested=65536 allowed=1024 room=-386 history=108554

Room then went -1196, -2706, -2905, -2979 while history kept growing. Three
defects behind it:

1. The ladder bottomed out on `user-prompt`. After #474 took the thinking,
   user prompts were the only pool left: 86% of that session's persisted
   history (25,425 of 29,454 tokens, largest part 44,648 chars) and 100% of
   what a forced pass could still reach. `mechanical_compact` had no branch
   for them, so it reclaimed nothing every request while the history grew past
   the budget.
2. The guard counted a no-op as work. `_replaced_part` was applied
   unconditionally, so a second pass over an already-stubbed history reported
   `cleared=18` and reclaimed 0 - the trace above is that shape (`cleared=384`
   on a 2-token change). A truncated part was also re-truncated every request,
   eroding it a little further each turn.
3. `BoundMaxTokens` sent the doomed request anyway: `min(requested,
   max(1024, room))` clamps to the floor when the room is negative, so a
   request already over the window went out asking for 1024 tokens of answer,
   the model spent them thinking, stopped on `length`, and pydantic-ai named
   1024 - a number the operator never set and cannot find in config.

**Design.** Two narrow changes, no new seam.

- `context.mechanical_compact` gains the last two rungs and an honest count:
  an OLD `user-prompt` that is itself oversized is truncated to the same cap
  (head+tail, never stubbed); the keep window is then escalated (halved down
  to 1/16) while the history is still over the budget, so a protected tail
  that alone exceeds it can also be reached; `_reclaim_part` returns the SAME
  part object when nothing changes and `_truncate_to_cap` leaves an
  already-marked part alone, so `cleared` counts real work. The newest message
  - the turn being served - is never truncated: mangling the live request is
  a silent misread, not a trim, and that case is a refusal instead.
- `run_pipeline.BoundMaxTokens`: `max_tokens` is never set above the room that
  is left (the floor no longer inflates it), and a request with NO room is
  refused with the numbers: `CONTEXT_OVER_BUDGET` on the trace plus
  `errors.ContextBudgetExhausted`. The refusal rides the compaction flag - with
  `models.compact_per_request = off` the operator opted out of trimming, so the
  provider arbitrates exactly as before. It is the one exception to the
  fail-open contract: a deliberate refusal, not a guard error. Both trace
  events now carry `windows`, so #467's chain-minimum budget (128,000 from
  deepseek-flash, not gemma's 262,144) is visible where the number is decided.

**Evidence.** Rebuilt the failing session's shape from its own persisted
messages (445 messages, 128,655 tokens against a 108,168 budget, room
-20,487): after the guard 100,503 tokens, 6 parts cleared, 7,665 room, fits;
a second pass reports `cleared=0`. Full suite: 1852 passed, 1 skipped, exit 0.
ruff clean, mypy clean (89 files), arch_lint unchanged at 98 findings
(measured against the same tree with the change stashed - same fingerprints).

## #488 - a room of 39 tokens is a refusal, and the ladder can now shed

**Problem (measured).** The reported failure is `Model token limit (39)
exceeded before any response was generated` - #477's sibling, one rung up. Run
GzZVx45Bflc, trace 06:27:25Z-06:31:31Z, same session:

    06:31:31 CONTEXT_COMPACTED  cleared=0 before=110336 after=110336 budget=110375
    06:31:31 CONTEXT_MAX_TOKENS requested=65536 allowed=39 room=39
             history_tokens=110336 reserved_tokens=17625 model_limit=128000
    06:31:35 RUN_ERROR  "Model token limit (39) exceeded ..."

Room walked 3487, 3442, 3395, 3057, 768, 3135, 2832, 2737, 2472, 2073, 1179,
894, 728, **39** over four minutes. Two defects:

1. #477's floor was bypassed by any positive room. `allowed = min(requested,
   room)` whenever `room > 0`, so the 1024 floor was consulted only when
   nothing was left at all - a room of 39 went out as `max_tokens: 39`.
2. The guard's target was the whole budget. Escalation stopped at
   `total_tokens(out) <= cm.available`, so the history was allowed to occupy
   100% of it with no room for the answer. And when the ladder is at its stub
   floor - `cleared: 0` at every rung, as here - nothing in it can free a token
   more, because stubbing is not removing: a long session's floor is the sum of
   its smallest parts (prompts are never stubbed, and are truncated only when
   they alone exceed the cap).

**Design.** Three changes, no new seam.

- `context.COMPLETION_FLOOR_TOKENS` (1024) is the one home for the completion
  floor and `ContextManager.completion_floor` the one place it is applied:
  `COMPLETION_FLOOR_TOKENS` when the history budget can afford it, half the
  budget when the window cannot (`MIN_COMPLETION_FLOOR_TOKENS` = 128 as the
  absolute floor). A floor the window cannot meet refuses every request instead
  of protecting one - a 8,142-token window with 6,942 of per-request overhead
  leaves 1,200 tokens of history room in total, and `tests/test_lifecycle.py`
  is exactly that configured case. `run_pipeline._MIN_COMPLETION_TOKENS` is
  gone: the guard reads the manager's floor, so the refusal threshold and the
  compaction target cannot drift apart. `ContextManager.history_target` =
  `available - completion_floor` is what compaction aims for, and the ladder
  escalates against it.
- `mechanical_compact` gains one opt-in rung, `drop_oldest`: when every part is
  already at its stub and the history is still over the target, drop the oldest
  complete turn groups (a group is a `user-prompt` message up to the next one,
  so a `ToolReturnPart` can never outlive its `ToolCallPart`; the newest group
  is the turn being served and a promptless history is left alone). Opt-in
  because the callers that PERSIST their result - run-start `maybe_compact` and
  the post-overflow retry - must not lose history; only the per-request guard,
  whose output shapes one wire request and is never persisted, passes it.
  `CONTEXT_COMPACTED` now carries `dropped` (counted by the caller as
  `len(messages) - len(compacted)`, so a removed message is not counted as a
  rewritten one) and `history_target`.
- `BoundMaxTokens` refuses when `room < floor`, not only when `room <= 0`: a
  tiny positive room is the same doomed request wearing a quieter number. The
  refusal still rides `models.compact_per_request`, so the opt-out path is
  unchanged and still clamps.

**Impact.** Nothing changes on a run that fits: `needs_compaction` fires at
0.8 x `available`, far below the new target, and a run that never reaches the
wall never drops a message. Only a history already at its floor is affected.
`HistoryManager.maybe_compact` and engine's overflow retry are unchanged
behaviourally (they do not pass `drop_oldest`), though their escalation now aims
1024 tokens lower - which is what makes room for the answer after a trim.

**Evidence.** `tests/test_context.py` 42 passed (6 new: the target leaves answer
room, the floor never exceeds what the window can give, the rung is opt-in,
whole groups only with the live turn kept, a promptless history untouched, a
call never orphaned). `tests/test_context_capabilities.py` 18 passed (3 new:
the measured room of 39 refuses naming its numbers, the guard reclaims a
history at its stub floor through the real seam with the caller's list
untouched, a wall the rung cannot clear is refused not sent). Context/caps set
(4 files): 70 passed, exit 0; `tests/test_lifecycle.py` 3 passed (the small
configured window that the fixed floor broke). ruff clean, mypy clean (90
files). Full suite: 1893 passed, 1 skipped (826s, `.scratch/gates_488.log`,
no failure line). A first full run on the fixed-floor version failed one
existing test - `tests/test_lifecycle.py::test_compaction_triggers_on_token_limit_from_config`,
a configured 8,142-token window whose 1,200 tokens of history room a flat
1,024-token answer floor refuses outright; that is what `completion_floor`'s
scaling fixed.

## R110 #475 - archive recall indexes the original, not just the header

**Problem.** #476's FTS index covered `subject` and `digest` only, so a memory
was reachable by the words that survived into those two fields. Measured on the
live archive (`.scratch/probe_archive_recall.py`, 4,457 rows): 1,530 rows
(34.3%) carry a rare word (in <=3 rows) that is in `original` but in neither
indexed field - mean 2.8 per row, median 0 - and through the real
`MemoryArchiveStore.search` **1 of 133** sampled rows was findable by its own
rare original word (0.8%). `subject` does not distinguish rows either: 260
share `exit code: 0`.

**Design.** Widen the existing index instead of adding a `memory_subjects`
join table (the original tech design #11). Under REQ-3 a deterministic,
LLM-free extractor can only emit words already in the text, so the join table
is a strict subset of indexing `original`, caps the labels at ~10, and fixes
none of the collided `exit code: 0` rows. The decision was put to the user
with the probe and taken: widen the index.

- `db._ARCHIVE_FTS_STATEMENTS` holds the index DDL (virtual table + insert /
  delete / update triggers) once, appended to `_SCHEMA`, so the fresh path
  and the upgrade path cannot drift.
- `Database._upgrade_memory_archive_fts` (in `_migrate`, before
  `_index_memory_archive`) reads the index's own column list: an index without
  `original` is the old #476 shape, so its three triggers are dropped, the
  virtual table dropped, and the statements re-run. The triggers go first
  because they live on `memory_archive`, not on the index - a bare DROP TABLE
  would leave them firing against a missing table. The rebuild is not
  duplicated: the fresh empty index is exactly what `_index_memory_archive`
  already detects.
- `MemoryArchiveStore.search` reads `original` in both candidate queries, and
  the ranking haystack is `subject + digest + original`; every returned hit
  has `original` popped, so `open` stays the one path back to the original
  (ADR #205).

**Evidence.** `tests/test_memory_archive.py` gains two tests (find by a word
only the original carries; an index at the old two-column shape is widened on
connect and still indexes rows written afterwards). The same probe run against
a copy of the live archive (`.scratch/probe_archive_widen.py`, sqlite backup
API, never the live file): index columns `['subject', 'digest']` before
connect and `['subject', 'digest', 'original']` after; **133/133** sampled
rows found by their own rare original word (0.8% -> 100.0%); FTS storage
0.98 MB -> 2.69 MB; `search("prefill")` returns 10 hits, none carrying
`original`. Full suite: 1855 passed, 1 skipped, exit 0; ruff clean; mypy
clean (89 files).

## R111 #478 - the delegation return envelope (DE-1)

**Problem.** A delegation answered with prose; nothing told the parent what
the child ran, what it touched, or what it could not finish. So "the subagent
said the tests pass" was unfalsifiable, and the only integration path for a
write delegation was retyping another agent's edit (PRD #4 REQ-2).

**Design** (tech design #8 §3.3, §4.2). `src/codingdude/delegation_result.py`:
the wrapper assembles every fact it owns (`delegation_id`, `function`, `model`,
`spend`, `diff`, `status`) and the child contributes only what the wrapper
cannot know (`claim`, `commands`, `files_touched`, `could_not_do`, `tests`) in
ONE fenced `delegation-result` block. Two fences on purpose: the child writes
`delegation-result`, the wrapper renders `delegation-envelope`, so a finished
return can never be re-read as a child's answer.

- `parse_result_block(text) -> (payload, defect)` is pure and total: the LAST
  block wins, unknown keys are ignored, wrong types are dropped and named in
  the defect, invalid JSON returns `(None, defect)` - a malformed block must
  not fail a run that already spent money.
- `assemble_result(...)` is the wrapper seam: a child that wrote no block gets
  `claim_source='prose'`, a claim taken from its first substantive line, and a
  recorded defect - a visible gap (REQ-14), never a silent one. A child that
  wrote a block the parser could not read gets `unparsed=True` as well, so
  "ignored the contract" and "answered it badly" stay two different failures
  (`has_result_block` is the guard). `files_touched` falls back to the patch's
  own `+++ b/` headers when the child reported none, so the edit list cannot
  be lost by omission.
- `DelegationResult.__post_init__` enforces the two invariants: `returned`
  needs a claim, any other status needs a reason.
- `render_envelope` renders ONE fenced `delegation-envelope` block whose body
  is line-oriented (`key: value`) because the reader is a model; the diff and
  the test excerpt keep their own fenced blocks after it (inside the envelope
  a ``` in a diff would end the fence) so neither is reformatted (`diff` has
  to stay byte-exact for a later `git apply`).
- `result_block_instruction()` is appended to the child's run input in ONE
  place (`brief_prompt(brief) + instruction`), so the contract cannot drift
  between the research prompt and DE-2's coding brief.

**Wiring** (`tools.build_delegation_toolset.delegate`): the return is the
child's prose plus the envelope. The abort path (the only one with no result)
carries `status: budget` and the abort message as `reason`, so a failed
delegation is data the parent can read rather than a string it must parse.
`delegate`'s schema is unchanged - a changed signature is a prompt-level
migration for every skill and eval.

**Evidence.** New `tests/test_delegation_result.py` (19 tests): prose fallback,
malformed and non-object blocks, last-block-wins, field round trip, wrong-type
dropping with defects named, unknown keys ignored, scope violations (forbidden
vs out-of-scope, plus the `src/a.pyc` prefix guard), patch-header file list,
the two invariants, the rendered diff staying byte-exact, the `unparsed` flag
distinguishing an ignored contract from a bad answer, the instruction naming
the fence the parser reads, and three end-to-end runs through the engine
(envelope present, prose-only marked prose, sandbox diff inside the envelope).
Five existing tests asserted the exact return string and now assert the
envelope contract (`test_delegation.py` x3, `test_delegation_budget.py`,
`test_delegation_exec.py`). Delegation set: 118 passed, exit 0.

**Review finding, fixed.** The evaluator flagged two drifts between the ticket
text and design #8: the ticket said `claim_source='envelope'`/`unparsed=True`
while the design fixes `claim_source: Literal['block','prose']` and makes
`unparsed` its own visible flag, and it named the parser `parse_envelope`
where the design names `parse_result_block`. The code follows the design
(`parse_result_block`), `unparsed` was added as a real field + render line,
and the ticket body was corrected - a ticket that disagrees with the approved
design is a defect in the ticket, not licence to drift the code.

## R111 #479 - the coding brief (DE-2, REQ-1)

**Problem.** A write delegation was handed the research prompt, whose first
line says "read-only research for the main agent" - the defect REQ-1 names -
and a task string with no boundary at all. So a coding child could widen its
own scope and the parent had no way to say "these files, proved this way".

**Design** (tech design #8 §4.1). `delegation.CodingBrief` carries the REQ-1
five: `files_in_scope`, `acceptance`, `partition`, `forbidden`,
`evidence_required` (plus `budget`, and the `symbols`/`contract`/
`contract_source` that `build_brief` already gathers from the workdir).
`coding_brief_prompt(brief)` renders them; `brief_prompt` (research) is
untouched - the two prompts are two functions, so they cannot drift into one
another.

**The invariant** is `coding_brief_is_scoped(files_in_scope, partition)`:
a named file list, or a partition that states the derivation. Empty plus
unstated is refused by `delegate(write=True)` with `refused: unscoped-brief`,
checked *before* the worktree is made and before any spend, because a refusal
that costs a worktree and a model call is not a refusal. Empty plus a stated
derivation is allowed: a partition written out is a boundary even when it is
expressed as a derivation.

**New prompt** `src/codingdude/prompts/delegation-coding.md`, chosen by one branch in
`delegate` (`instruction_prompt = 'delegation-coding' if write else
'delegation'`): it says the child works in its own git worktree, that the
change returns as a diff the parent applies, and that an unrun claim is worse
than an empty evidence list. The research prompt still says "read-only
research" - correct for that path, and the test asserts both directions.

**Schema.** `delegate` gains the five model-visible arguments. It also had *no
description at all* (`tool.description` was `None`), so five undocumented
arguments would have been unusable; a short docstring now names both paths and
the two arguments a write delegation must supply. That description is part of
the tool-schema tax - four lines, not four paragraphs.

**Envelope.** The brief's boundary is what makes DE-1's `scope_violations`
live: `_envelope` now passes `files_in_scope` (write path only) and
`forbidden`, so a child that edits outside its scope produces a populated
`scope_violations` line instead of an empty one.

**Evidence.** `tests/test_delegation_brief.py` grows from 6 to 13 tests: every
`CodingBrief` field renders; the coding brief and the coding prompt carry no
"read-only" wording while the research prompt still does; the scoping
invariant in all five shapes (files, partition, whitespace partition, both
empty, None); `delegate(write=True)` with no boundary is refused with
`unscoped-brief` and the child model is never called; a coding delegation's
child sees `Coding brief:` / `Files in scope` / `Acceptance` / `Partition` and
no "read-only research"; the delegate tool's description names the new
arguments and the schema exposes all five. Five existing write-path tests
called `delegate(write=True)` with no boundary - the old contract - and now
pass `files_in_scope` (`test_delegation_exec.py` x4,
`test_delegation_result.py` x1). Delegation set: 125 passed, exit 0.

## R111 #480 - one hop as a control, not by omission (DE-3, REQ-12)

**Problem.** The one-hop rule held only because `build_delegation_toolset` is
appended in the main agent's assembly and nowhere else
(`plugins/__init__.py`). A refactor that handed the toolset to a child would
have made depth infinite, silently - and no test could have failed.

**Design** (tech design #8 §3.6). `MAX_DEPTH = 1` is a module constant, not a
config value: this is a safety property, not a tuning knob.
`build_delegation_toolset(..., depth: int = 0)` carries how deep the assembly
is, `PluginContext.delegation_depth` defaults to 0 (a main-agent run) and
`plugins.build_all` passes `depth=ctx.delegation_depth`. At the top of
`delegate`, `depth >= MAX_DEPTH` emits
`DELEGATION_REFUSED{reason:"depth", depth, max_depth, task, function}` and
returns a refusal naming the limit - *before* the worktree is made and before
any spend, so a refused delegation costs nothing. The rule is now an assertion
about behaviour rather than an accident of wiring.

**Depth propagates.** The child's own toolset assembly runs at `depth + 1`
under `if depth + 1 < MAX_DEPTH:`. With `MAX_DEPTH = 1` that branch never
fires - the child receives no delegation toolset at all, which is what "one
hop" means - but raising the constant makes depth propagate instead of
silently resetting to 0 per level.

**Evidence.** `tests/test_delegation.py`:
`test_a_child_at_max_depth_is_refused_by_name` builds the toolset at
`depth=MAX_DEPTH`, calls `delegate`, and asserts the refusal text, exactly one
`DELEGATION_REFUSED` with `reason == 'depth'` and `depth == MAX_DEPTH`, and no
`DELEGATION_STARTED` (nothing was spent);
`test_the_plugin_context_hands_the_delegation_depth_over` reads
`plugins.build_all`'s source for `depth=ctx.delegation_depth` and asserts the
`PluginContext` default is 0 - a wiring check, because dropping that argument
would leave every child at depth 0 and restore the omission DE-3 exists to
remove. Delegation set: 20 passed, exit 0.

**Impact.** Additive and defaulted: `depth` is the last keyword parameter, so
the existing callers (plugins + tests) are unaffected and a `depth=0` call is
byte-identical to before. One new trace event type. Landed as `19e79d3`
(3 files, +80/-1); the design record was written at close-out after the
opening session's claim went stale.

## R111 #482 - the gated apply primitive (DE-5, REQ-3 + REQ-6)

**Problem.** Nothing in the tree applied a patch. A write delegation returned a
diff in the envelope and the main agent had to retype it - `edit_file` after
`edit_file` - which loses the author (the change looks like this agent's work),
loses the boundary the brief set, and cannot say "this was refused" in a way a
reader can act on. The tree's own words were "proposed, not applied".

**Design** (tech design #8 §3.5 + §4.4 + §4.5, ADR #201, ADR #211).
`src/codingdude/apply.py` is the whole mechanical half:

- `apply_patch_checked(workdir, patch)` - `git apply --check`, then `git apply`.
  Never `--3way`, never fuzz, never hand-merge: a patch that does not apply as
  it stands is refused, and `_failure_detail` turns git's own
  `error: patch failed: <file>:<line>` into "hunk at <file>:<line> does not
  apply to the current tree".
- `reverse_apply(workdir, patch)` - `git apply -R`, so a rollback restores the
  bytes it took (the acceptance half's rollback path, DE-6).
- `touched_units(patch, workdir)` - units are `file:symbol` resolved from the
  patch's own CHANGED lines against the file's current symbols
  (`langs.spec_for` + `tsedit.ts_symbol_spans`, one implementation for every
  language), degrading to `file:*` when there is nothing to resolve. Only
  `+`/`-` lines count, not a hunk's three lines of context: counting context
  made every function near a change a unit of it and collided two delegations
  that never touched the same code.
- `detect_collision(incoming, units, applied)` - a unit claimed twice is a
  `CollisionReport` naming BOTH delegations (REQ-6). Nothing is merged and
  nothing is dropped silently.
- `DelegationLedger` - run-scoped, keyed by delegation id, carrying the diff,
  the brief's `files_in_scope`/`forbidden`, and which delegation landed which
  unit. No DB: a patch is a decision seconds old (tech design #8 §4.3).
- `apply_delegation(ledger, workdir, delegation_id, plan_id=..., before_apply=...)`
  is the one entry point. Its ORDER is the contract: blank patch, unscoped
  brief, `scope_violations` and collision are all decided BEFORE `before_apply`
  is awaited, so no tier can unlock a refusal; then the gate, then
  `apply_patch_checked`, then the units are claimed.

**The gate** (ADR #211). `approvals.APPLY_PATTERN = 'apply_delegation'` is the
one Pattern Approval that unlocks an apply - gated on first use in a Session,
unlocked for the rest of it, like `python -m pytest`. `ApprovalPolicy.decide`
explicitly excludes that pattern (an approved apply is not a shell family, so
approving one unlocks no command), and `_resolve_gate` gained a `pattern`
override because an apply's command text is a description, not a command with a
derivable pattern. `--yolo` and `unattended` keep full-off semantics;
`assisted` auto-approves like every other gate.

**The tool.** `build_delegation_toolset` returns `[delegate, apply_delegation]`
(`plan_fanout` joins it in DE-4, #481); `delegate` records a returned write diff on the shared ledger, and
`apply_delegation(delegation_id, plan_id='')` traces `APPLY_STARTED` /
`APPLY_COMPLETED` (verdict, reason, author, files, units) and returns
`render_verdict(...)` - line-oriented, because the reader is a model.
`ApplyVerdict.author` is `delegated:<function>`: the change's author is never
this agent.

**Impact.** The subagent never receives this toolset (one hop by omission, now
backed by DE-3's refusal guard - #480), so a child cannot apply its own patch.
Additive to the approval surface: one new pattern, one new tool. Twelve assertions in
`tests/test_delegation.py` unpacked the delegation toolset as a single tool and
now name `toolset.tools['delegate']`
(`test_delegation_budget.py:53`, `test_delegation_spans.py:127` likewise) -
the cost of the toolset carrying two tools, not a behavioural change to any of
them.

**Reading the patch** - the three defects the release review found were all in
`_patch_hunks`, and all three were load-bearing:

- *Driven by the hunk header's own line counts*, not by guessing from a line's
  first character. The old reader matched only `+++ b/<path>`, so the next
  file's `--- a/other.py` was consumed as a deleted line of the file before it:
  a multi-file patch claimed a line number of the wrong file in the wrong
  section, and the resulting `file:*` refused two delegations that never
  touched the same code (`test_a_multi_file_patch_claims_each_files_own_units_
  and_no_spurious_one` fails on the old reader with `src/app.py:*`).
- *A deletion names the file by its pre-image path*, because `+++ /dev/null`
  names no file. A deletion-only patch was refused with a fabricated "no
  unified-diff headers", and a deleted file was invisible to the brief, so a
  forbidden path was removed AFTER the gate.
- *The file list is `delegation_result.patch_files`* - one definition, already
  the envelope's - so a deletion and BOTH sides of a rename are checked against
  `files_in_scope`/`forbidden`. A rename whose old path the brief excluded is
  refused, not landed.

**Evidence.** `tests/test_apply.py` 20 passed, exit 0; delegation set
(`tests/test_delegation.py`, `tests/test_delegation_exec.py`,
`tests/test_delegation_brief.py`, `tests/test_delegation_result.py`,
`tests/test_apply.py`, `tests/test_interactive_approvals.py`) 83 passed, exit 0;
`uv run pytest -q` 1913 passed / 1 skipped, exit 0; `ruff check src tests`
clean; `mypy` clean (91 source files); `arch_lint` 104 findings, none in the
files this ticket touched.

## R111 #481 - partition derivation and the fan-out quote (DE-4, REQ-7 + REQ-8)

**Problem.** `delegate` spawns one child per call, so the parent could fan out
over anything at all - two files that import each other included - and it was
never priced: nothing derived a boundary, and nothing said what staying serial
would have cost.

**Design** (tech design #8 §4.3 + §4.8, §6 "fan-out theatre").
`src/codingdude/partition.py` is the whole derivation and the whole price:

- `plan_partition(task, files, *, workdir)` -> `PartitionPlan{basis, units,
  quote, refusals}`. Candidates are union-found into units over the pairs where
  one imports the other (`impact.candidate_coupling`, new), so transitively
  coupled files collapse into ONE unit. One unit is not a fan-out: verdict
  `serial`, reason `single-unit`, refusal naming the coupling.
- `impact.candidate_coupling(workdir, files)` is new public API in `impact.py`
  for one reason: `impact_graph` skips the changed files themselves when it
  walks, so two candidates that import each other come back as two orphans. The
  import resolution is reused, not re-derived.
- `basis='frozen-contract'` is the only legal fan-out where derivation cannot
  reach (a non-source candidate has no import edges). Each unit carries the
  `## Contract` section `delegation.find_contract` bound to its own symbols,
  plus `contract_source`. No contract -> `serial` with reason `coupled`. ONE
  contract covering more than one unit is `collision_risk='likely'` - both
  children would be editing against the same frozen interface.
- `FanoutQuote` is priced by `_priced`, and `take` needs BOTH halves of the
  guard: `briefs + returns + reentry < serial_tokens`, and a collision risk
  that is not `likely`. Coupling derives risk: `none` (disjoint, no shared
  dependent), `possible` (a file outside the partition depends on more than one
  unit, or the boundary is a contract rather than a derivation), `likely`.
- The numbers are ESTIMATES and say so in every rendering (`quote.estimate`,
  `ESTIMATE_NOTE`): `CHARS_PER_TOKEN` reused from `context.py` (the one
  constant the budget maths already uses), `SERIAL_CONTEXT_FACTOR = 2` (a
  serial agent reads a unit and carries it while editing),
  `RETURN_PER_BRIEF = 1` (a child returns an envelope, not its files),
  `REENTRY_CHARS_PER_UNIT = 400`. A quote that pretends to be a measurement is
  the defect the claim checker exists for.
- `PlanRegistry` is in-memory and run-scoped (the per-toolset instance): a plan
  is a decision seconds old, and a stale plan is worse than an absent one.
  `register` mints a `plan_id` ONLY for `verdict='take'`; `take(plan_id,
  tasks)` refuses `unknown-plan`, `stale-plan` (a newer plan has been
  registered since) and `task-count-mismatch`. DE-7 (`delegate_many`) is the
  caller this seam exists for.

**The tool.** `plan_fanout(task, files=None)` is read-only and spends nothing:
it derives, registers, emits `FANOUT_PLANNED{plan_id, units, quote}` and
returns the plan as JSON (indented, `render_plan`). `files` defaults to the
paths the task text names that exist in the workdir (`candidate_files`). A
`serial` verdict returns the plan with `plan_id` empty - the tool never mints
an id it could not honour.

**Impact.** `build_delegation_toolset` now returns `[delegate,
apply_delegation, plan_fanout]`; no test pinned the count, and `delegate`'s
schema and return are unchanged (the prompt-level migration the design
forbids is not taken). Additive elsewhere: one new module, one new public
function in `impact.py`, one new tool, one new event. `partition` imports
`context.CHARS_PER_TOKEN`, `delegation.find_contract`/`verify_symbols` and
`impact.impact_graph`/`candidate_coupling` - all existing seams.

**Known limit, stated rather than papered over.** Coupling is transitive over
the candidates only: `a -> x -> b` with `x` outside the partition reads as two
units, because the graph yields direct importers, not paths. That is what
`collision_risk='possible'` and `apply.detect_collision` are there to catch.

**Evidence.** `tests/test_partition.py` 12 passed, exit 0 (disjoint -> `take`
with two units; coupled -> one unit, `serial`; frozen contract with
`contract_source`; one contract over two units -> `likely` -> `serial`; a
long task -> not cheaper -> `serial`; the three registry refusals; `plan_fanout`
mints no id on `serial`). Regression net `tests/test_delegation.py`,
`test_apply.py`, `test_delegation_brief.py`, `test_delegation_budget.py`,
`test_spend_ceiling.py`, `test_impact.py` 153 passed; with `test_context.py`
104 passed; `ruff check src tests` clean; `mypy` clean (92 source files);
`arch_lint` 103 findings, none introduced here (the two this ticket created -
a duplicated `_tokens` body and a duplicated `_run` test helper - were fixed,
not waived).

## R112 #489 - the answer room: a thinking model is given what it will spend

**Problem (measured).** Run 2bec7ce1fab441fb, 2026-12-25T06:56Z:

    CONTEXT_COMPACTED  cleared=0 before=110336 after=110336 budget=110375
    CONTEXT_MAX_TOKENS requested=65536 allowed=25100 room=25100
    RUN_ERROR "Model token limit (25100) exceeded before any response was
               generated. Increase the `max_tokens` model setting ..."

The third member of the context-wall family (#477 clamped to 1024, #488 clamped
to 39) and the first that is not about the prompt: the request FITTED, and the
model spent the whole 25,100-token room thinking before a usable part. Three
separate causes, one diagnosis — nothing in the harness knew what a thinking
model costs.

1. **The answer floor was written for a model that answers immediately.** A
   flat `COMPLETION_FLOOR_TOKENS` (1,024). Measured on this model at
   `reasoning_effort=high`: 25,100 tokens thinking, no answer. Its endpoint
   advertises `top_provider.max_completion_tokens = 32768` and nothing read it.
2. **A spent answer room had no recovery.** #466's retry keys on a provider
   refusal that states prompt and window (`context_overflow_from`);
   `OutputTokenLimitExceeded` states neither, so the run died where trimming
   would have made room.
3. **The fallback hid it.** #466 exempted a prompt overflow from failing over,
   not this shape, so a spent room escalated to a paid remote model. The worker
   log for that session holds 29 consecutive local `400`s, each answered by
   DeepSeek, with nothing in the trace to say so.

**Design.** Three changes; no new seam, and each one has a single home.

- *The floor is the model's own allowance.* `context.probe_model_limits` returns
  `(window, completion cap)` from ONE `/models` read, because the boot probe
  runs per slot and a second request for a fact the first answer carried is
  waste (the call log caught me: `test_prime_measures_each_configured_slot_once`
  went from one GET to two). The cap is read at the top level and under
  `top_provider` — the measured shape. `completion_limit_for(name)` matches on
  the bare name like every window lookup; `thinking_answer_floor(*names)` is
  the smallest measured cap across the failover chain (any member may answer —
  the #467 rule) and `THINKING_ANSWER_FLOOR_TOKENS` (8,192) when nothing was
  measured, which is the normal state for a remote endpoint nobody probes.
  `ContextManager(answer_floor=…)` feeds `completion_floor`, still capped by
  `available // 2` and floored by `MIN_COMPLETION_FLOOR_TOKENS`, so the #488
  refusal rule is not weakened for thinking models.
  `run_pipeline.thinking_reaches(resolved, thinking)` is the ONE answer to "does
  this run's model see a thinking level", read by `model_settings` (which puts
  `thinking` on the request) and by `context_manager_for(..., thinking_on=…)`
  (which reserves the floor): a level the model never sees buys no thinking
  tokens, so it reserves nothing and the history keeps the room.
  `Engine._configured_thinking(phase)` likewise collapses the run's level
  (config or phase override) into one place, shared by `_prepare_history` and
  `_assemble_agent`.
- *A spent answer room is retried, not re-asked blind.*
  `errors.output_token_limit_from(exc)` is `OutputTokenLimitExceeded` but NOT
  `IncompleteToolCall` (a tool call cut off mid-arguments is not fixed by
  trimming history, and retrying it spends a request to find the same wall).
  `Engine._trim_after_overflow` gained the second branch: reload the PERSISTED
  history (the per-request guard is request-scoped, so what the provider saw
  was trimmed and what is stored is not), target `cm.history_target` — which
  already reserves the model's allowance, so the guard's target and the retry's
  target are one number — `mechanical_compact(..., force=True)`, persist, and
  trace `CONTEXT_RETRY {reason: 'output token limit', answer_floor,
  target_history, estimated_before, estimated_after}`. Nothing reclaimable →
  the original error stands, because a history already under the target has
  nothing to give.
- *A failover is never silent.* `errors.failure_roots` is the one walk of an
  exception chain or group (`worker._root_causes` now delegates to it), so the
  RUN_ERROR text, the resume predicate and the output-limit check all see the
  real cause instead of "All models from FallbackModel failed (2
  sub-exceptions)". `_failover_on(exc, on_failover)` exempts both spent-window
  shapes — one decision, one reason: what failed is the budget this run sized,
  not the endpoint — and reports every other failure on its way to the
  fallback. `Engine._note_failover` logs a warning and emits `MODEL_FAILOVER
  {error, error_type, context_overflow, output_token_limit}` into the running
  run's trace; `Engine._failover_sink` is set for the run's duration and
  cleared in its `finally`, so the chain (built once at boot by `build_model`)
  always reports into the run that is actually happening.

**Live (127.0.0.1:10100, the model that failed):** window 262,144, cap 32,768
read from `top_provider.max_completion_tokens`; `context_manager_for(...,
thinking_on=True)` answers `completion_floor == 32768`, `history_target ==
229376`; with the level off, `completion_floor == 1024` and the history keeps
the room.

**Evidence.** `tests/test_context.py`, `tests/test_context_limits.py`,
`tests/test_context_retry.py`, `tests/test_context_capabilities.py` → 114
passed, exit 0; `uv run pytest -q` → **1925 passed, 1 skipped**, exit 0
(750.25s); `uv run ruff check src tests` clean; `uv run mypy` clean (91 source
files); `arch_lint` 104 findings, **0** new (checked against the diff's added
lines); `uv run pytest tests/test_claim_check.py` 58 passed.

Two failures the full suite caught that the targeted set could not: the
roadmap heading test (my `create_roadmap_item` title came through doubled as
`## R112 — R112 - …`, and the ASCII hyphen is not the em dash the parser
expects) and `tests/test_context_reserve.py`, whose stubbed `context_manager`
lambda did not accept the new `thinking_on` keyword. Both were the tests doing
their job; neither was a defect in the fix.

## Settings - the Config panel is replaced

The Config panel asked for `provider:model` strings, base URLs and token limits
before anything worked. `panels/settings/` replaces it: a line saying whether a
message would reach a model, the model by name, a row per function, connections,
and the rest under Expert settings. The logic is pure and lives in
`frontend/src/settingsModel.ts`; the panels only render it.

- **Every choice saves at once and has an exact Undo.** There is no Save button
  to forget. Undo writes back the values that were there, not a default.
- **"Same as your model" is equality, not a new config value.** Changing the
  main model moves the slots that named the old one and leaves the rest. The
  config shape is unchanged, so hand-written files keep working.
- **A thinking level is never rewritten by a model change.** Levels belong to
  the function. When the model lacks the saved level the row says what is used
  instead, following the same rounding the request path applies.
- **Keyless loopback servers are first-class.** They were reported as having no
  key and never listed. Checking one reads `/models`; it never starts a
  generation.
- **The evaluator role covers every review.** `review_diff` and the plan review
  ran on the subagent model. Both now resolve the `evaluator` entry, and an
  entry with only `thinking` keeps the subagent model at that level.

*Every function's model has the backup.* `Engine.function_model(name)` builds a
helper's, specialist's, evaluator's or reviewer's model as `WithBackup`: the
configured `fallback` behind it, `FitsOwnWindow` as in the main chain, and the
function's own model name, so budgets and records stay about that one while spend
is priced by the model that answered. The run hands it to its tools as
`PluginContext.model_resolver`. `fallback == main` ("No backup" in Settings) now
means none anywhere; it only held for the main model itself. `MODEL_FAILOVER`
carries `model` and `backup`, the chat shows them (`runs.takeover`), and a review
from the button says it in its last line. Memory extraction and summaries keep
none: they can be skipped, and run when nobody is watching the spend.

## R114 — thinking is a per-role setting; `off` reserves nothing

Two defects, one change, because they are the same defect seen twice: a knob
that decided for every role at once.

**The contradiction.** `[models] thinking` was the fallback for every
`[models.functions.<name>]` entry *and* the level the main agent itself ran at
(`_configured_thinking` read it directly). So one global value silently
overrode the one thing per-role config existed to express, and no run could
say which level it had actually used. Worse, the level was unreachable in
practice: a phase boundary only fires from a `[function:X]` plan tag, so the
six specialist entries applied only to tagged phases and `delegate(function=…)`.

**The over-reserve.** `thinking_reaches()` tested `thinking is not None`, so
`off` (which `parse_thinking` returns as `False`) was indistinguishable from
`high`: `context_manager_for(thinking_on=True)` raised the answer floor to
`chain_answer_floor` (8,192 measured live) while the run would spend nothing
on thinking — 7,168 tokens of history given away for nothing. Fixed by
`bool(thinking)`, so only a real level reaches the model. Measured: floor
8,192 with a level, `COMPLETION_FLOOR_TOKENS` (1,024) with `off`/unset.

**The design.** One source of truth per run: the *role*. `main` joins the
fixed registry (`functions.py`) as the session's own role — the one carve-out
from the read-only delegation lock, because it is the session, not a child, so
its `tool_policy` lists `shell`/`edit`/`delegation`. `delegate(function='main')`
is a `ModelRetry` (the carve-out is role resolution, never a child session).
`resolve_function_config` no longer falls back to a global level: an unset
role says `None` (provider default) rather than inheriting a decision made for
everyone. Resolution stays one seam: `[models.functions.<name>]` entry →
subagent slot → main slot, model and thinking from the same entry so they
cannot disagree; `_resolve_run_model(role=…)` takes an untagged run's model
from the role too. `[models] thinking` is retired and **fails fast at load**
naming the replacement — silence is how the main agent ended up with a setting
no role could explain. A session's role is operator-chosen and persisted
(`sessions.role`, additive PRAGMA-guarded ALTER; `POST/GET
/sessions/{id}/role`, validated against the registry → 422 naming it), so the
same session can run as `coder` without a plan tag.

Impact: `ModelLineup.thinking` removed (both serialization sites, the parse
site, the template comment); `_configured_thinking(session_id)` and
`_prepare_history`'s phase branch take the role; `review_diff` resolves the
`evaluator` role instead of the retired global; `PhaseTransition.thinking`
still wins for its own run (the plan tag is the more specific fact).
`SessionInfo` gains `role`.

Evidence: `uv run pytest -q` → **1949 passed, 1 skipped**, exit 0 (838.44s);
`uv run ruff check src tests` clean; `uv run mypy` clean (91 source files).
New pins in `tests/test_thinking_roles.py` (14: `main` is a registry role with
the session capabilities, thinking resolves only from the role entry, `off`/
`none`/`false`/`disabled`/unset reach nothing, a real level does, the floor
delta) and `tests/test_session_role_api.py` (default None = main, round-trip,
unknown role 422 naming the registry). Updated to the new contract:
`test_functions.py` (registry is main + six; no global fallback; `main` role
accepted by `ModelLineupIn`), `test_config.py` (+ the retired-key fail-fast),
`test_config_api.py` / `test_config_secrets.py` / `test_project_models.py`
(thinking rides on the role).

Two things found and repaired on the way in, not part of R114: `tools.py` had
lost eight imports and had `build_ci_toolset`'s def line spliced over by a
stray `build_partition_toolset` — the file did not parse, so nothing imported;
and three untracked placeholder modules (all `# TODO: Implement` stubs) were
left `SyntaxError`-truncated and broke the AST-scan guards in
`test_agent_caps.py` / `test_tracing.py`. Both removed; nothing referenced
them.

**The panel still offered the retired knob** (found on the live dev server, not
by a test). `ModelsConfig.jsx` (removed) section 4 rendered a `thinking` select bound to
`model.thinking` and the per-role select's empty option read `(global setting)`;
the payload no longer carries the key, so touching that dropdown and pressing
Save hit `save_models`' unknown-key guard — proven against a throwaway config
home, not the operator's: `SAVE with thinking: REFUSED -> unknown model
settings: ['thinking']`. The select is gone, section 4 is now "Advanced —
limits", and the empty option reads `(provider default)` — the honest meaning
of an unset role. Bundle rebuilt: `/health` reports `ui.stale: false` with sha
`19e79d3-dirty`. Evidence: vitest 351/351, `npm run build` exit 0, full
`uv run pytest -q` → 1949 passed, 1 skipped, exit 0.

## R115 #494 - the kill was complete; the test's eyesight was not

**Which of the two was it.** The ticket asked not to paper over the flake
without knowing whether the kill is incomplete. Measured on Windows with a
probe that ran 64 cancellations and 64 timeouts under eight-way concurrency and
asked two questions of every killed process: 0 of 128 were still running, and
the test's own probe called 68 of them alive. The test asked whether
`OpenProcess` succeeds. It does for a dead process while anyone still holds a
handle, and asyncio's transport holds one until it is collected.
`processes._pid_alive` already asked the right question
(`WaitForSingleObject`), so the tests now use it and the second probe is gone.

**Two defects the investigation did find in `run_captured`.**

- A cancelled command stayed `running` in the `ProcessRegistry` forever: only
  the timeout path called `finish`.
- `taskkill` is itself a process with a timeout. When it failed, the timeout
  path polled for an exit nobody had caused, without end.

**Design.** `_end_tree(proc, registry)` is the one teardown for both paths: kill
the tree, wait for the exit, close the pipes, record `killed`. If the tree kill
has not shown up as an exit within `_KILL_GRACE_SECONDS`, the direct child is
terminated by handle, so the wait always ends. Cancellation awaits it under
`asyncio.shield`, so the child is reaped before `CancelledError` propagates and
a test can assert that with no sleep.

**Limit, stated.** The by-handle fallback reaches the direct child only. If
`taskkill` fails, grandchildren survive; a Windows job object would close that
and is a larger change than this ticket.

## R111 #483 - acceptance is re-derivation, not belief (DE-6, REQ-4)

**What it does.** `apply_delegation` now runs patch -> gate -> verdict as one
step. `acceptance.resolve_gate_command` picks the gate, `acceptance.rederive`
runs it and the return's claims in the workdir, and anything that does not
survive is reverse-applied. `ApplyVerdict` refuses to be constructed as
`accepted` without a green `CommandEvidence`, and `apply` calls `rederive`
directly rather than through an injectable hook, so there is no seam through
which a verdict could be accepted unproven.

**Order of the gate, a conflict resolved.** Design #8 section 4.6 puts the
brief's `acceptance` first; ticket #483, written later, puts the project's
`[fleet].gate` first. The ticket wins, and it is the safer order: the brief is
written by the agent whose work is being judged. `[fleet].gate` lives in the
project's `.codingdude.toml`. The brief's `acceptance` is still re-run second.

**Open tree or professional tree, a second conflict.** Design section 4.4
reserves a refusal on a false claim for the professional tree. Ticket #483 asks
for it here ("a contradiction blocks acceptance and names which claim failed"),
so it is here.

**Decisions worth stating.**

- *The gate is chosen before the patch lands.* A patch cannot pick its own gate.
- *A claimed command is text a child model wrote.* `--yolo` approves every
  command, so the policy alone would let a claimed `git push` push. A claim is
  executed only if it is one plain test, lint or type-check command, the policy
  allows it, and the workdir has the program. Otherwise it is `not-re-derived`
  and the verdict says so.
- *The gate's own commands need shell consent.* The apply Pattern Approval
  grants no shell command (#482), so an unapproved gate raises its own card,
  asked while the tree is still untouched.
- *Only a claim of success can be contradicted*, on exit codes, and a child is
  held to its last word per command.
- *One application at a time.* `DelegationLedger.applying` is held from patch to
  verdict: a model can emit two applies in one turn.
- *Stopping mid-gate takes the change back out*, then re-raises.

**The defect this uncovered.** No real delegation could be applied. The
delegation tool captured the sandbox diff with `.strip()`, and a patch without
its final newline is, to git, corrupt. Every test of #482 built its patch with
`git diff` directly, so none saw it. The capture also glued git's stderr warnings
to the patch, lost work the child had staged or committed, and carried bytecode
in as unappliable binary files. `_worktree_patch` returns git's stdout untouched,
measured against the commit the worktree started from. The new tests go through
the production tools, from the child's edit to the verdict.

## R111 #484 - consolidated fan-out: apply one, gate, apply the next (DE-7)

**What it does.** `delegate_many(plan_id, tasks)` runs one child per unit of a
`plan_fanout` plan inside one tool call, then lands the returns in plan order,
each behind its own gate, and answers with ONE summary
(`consolidation.ConsolidationSummary`). `consolidation.py` owns the order, the
collision verdicts and the rendering; `tools.py` owns consent, the children and
the spend.

**Decisions worth stating.**

- *Everything that can refuse for free refuses first*: depth, plan id, task
  count, approval policy, function profile, gate, budget share, then consent.
  Consent is one card naming the files, asked before any child spends.
- *A plan is taken once* (`PlanRegistry.retire`). Its units have landed or been
  refused; running it again pays for the same answer.
- *Collisions are decided over the untouched tree.* Once one of the two has
  landed, "neither" is no longer available. `detect_collision` now honours what
  its docstring always said: `file:*` contains every unit of that file and a
  class contains its methods. It used to compare strings, so a module-level
  change and a function change in one file slipped past each other.
- *Each child spends on its own accumulator*, folded into the run's in list
  order. Snapshots of a shared one would charge a child for what its siblings
  spent meanwhile. The price is that no child can see the session's ceiling
  being approached, so `delegation.fanout_share` splits what is left between
  them up front.
- *One child's failure is its own.* A dead endpoint becomes an `aborted` return;
  an operator halt or a cancellation still stops everything, with the spend
  billed and the worktrees gone (`worktrees.delegation_worktree`).
- *The gate is chosen once per consolidation*, so an early change cannot
  redefine the gate the later ones face.
- *The diffs are not in the summary.* They are in the tree; N diffs in the
  generalist's window is the cost fan-out exists to avoid (PRD Q1).

**Fixed on the way.** A delegation staffed by a function profile was billed under
the default subagent model's name; it is billed under the model that ran.

**Limits, stated.** Children branch from `HEAD`: they do not see uncommitted work
in the main tree, including changes an earlier consolidation just landed there.
And the gate has no baseline: a tree that was already red blames the first
return.

## R111 #485 - the consolidation is graded by something that did not build it (DE-8)

**What it does.** After the last application `delegate_many` hands the summary to
`WorkEvaluator.evaluate_consolidation`: a fresh, read-only session that sees each
specialist's task, its claim, the gate evidence, what did not land, and the
assembled diff. Its record becomes `ConsolidationSummary.grade`, and
`ConsolidationSummary.accepted` is true only when something landed and that grade
is PASS. The event is `CONSOLIDATION_GRADED{verdict}`.

**Decisions worth stating.**

- *Only the assembled diff is graded*, not `git diff HEAD`: the workdir may hold
  the user's own unfinished work.
- *No verdict is NEEDS_WORK*, whatever the cause: silence, a spent budget, a dead
  endpoint. No grader at all reads NOT ACCEPTED, "not graded".
- *The grade is kept on the ticket attempt but never counts for it.* Release looks
  for any PASS on the attempt and the cap counts records, so a consolidation PASS
  written there would have unblocked a release and three of them would have used
  up the ticket's own passes. `ExecutionStore.ticket_evaluations` is what both
  read now; `evaluations` stays the whole history.
- *A refused change stays in the tree.* Unlike a red gate, NEEDS_WORK is an
  opinion about work whose gate is green, and the findings are only actionable
  with the code in front of the reader. The summary says NOT ACCEPTED first and
  says what to do.
- *`evaluate` and `EVALUATOR_CAP` are untouched*, as the ticket requires. The
  price is that the agent assembly is written twice, and the docstring says so.

## R111 - what a writing subagent gets (after the model comparison)

- *Edit tools.* `edit_file`, `edit_symbol` and `write_file` over its own worktree,
  behind the same checks as the main agent's. `build_toolset(refuse_edit=...)`
  names a path outside the brief at the edit; before, the whole patch was refused
  after the run. Without an isolated worktree there are none.
- *The tree as it is now.* `delegation_worktree` starts from a commit of
  `content_tree`, on no branch, so uncommitted and untracked work is there, a
  second fan-out builds on the first, and the patch holds the child's change
  alone. The user's index and branches are not touched. Ignored files stay out.
- *Finding its way.* `ast_tools.navigation` (`find_definition`, `find_references`,
  `call_graph`, `impact`)
  for every child, the evaluator and the reviewer. They read the files, so they
  are right in a child's own worktree. CodeGraph is not given: started inside a
  worktree it answers from the main tree's index and misses the child's edits.
- *`ruff_check.new_findings`.* The changed files before and after, only what is
  new, only where the project configures ruff. One repair round on the same
  history and limits; what is left goes in `could_not_do`. A repair that dies
  does not lose the work. `RUFF_CHECK` is the event.
- *Its own price.* `delegation_outcomes.seconds` is new. `FanoutQuote` carries
  `children_tokens`, `children_seconds` and `children_basis`: the median of the
  last 20 coding children on that model, per unit and per wave. Without history
  only what they must read is known, and the text says so. The approval card shows
  it. The verdict still weighs the generalist's context alone: children always
  cost more tokens in total, so counting them there would refuse every fan-out.

## R111 #486 - outcomes, refusals and the cap (DE-9)

**What it does.** `delegation_outcomes` gets a row when a child comes back,
stops on its budget or dies, and its verdict when the return is validated.
`db.delegation_track_record` reads it per (profile, model); a profile on three or
more refusals in a row is named at the end of the fan-out's answer. Every
`DELEGATION_REFUSED` and `APPLY_REFUSED` carries one reason from
`outcomes.REFUSAL_REASONS`. `[delegation].max_parallel` is 1..4, default 2, and
the quote prices it as `waves`.

**Decisions worth stating.**

- *Two vocabularies, one mapping.* `ApplyVerdict.reason` tells the agent what to
  do next and is finer than the ticket's eight reasons; `refusal_reason` folds it
  onto the closed set and the event carries both.
- *`scope-violation` is now its own verdict.* A path the brief forbade and one it
  never named were both `forbidden-path`. The first is a child ignoring its
  brief, the second often a brief too narrow for the work.
- *A project with no gate is refused as `red-gate`*: nothing can turn it green.
- *The token columns are a copy.* `usage` stays the only home of spend, and
  `session_usage` does not read the new table.
- *The last verdict wins.* A return refused once may be applied later.

## R111 #487 - the probe, and what it changed (DE-10)

`tools/fanout_probe.py` runs one ticket through the production engine twice, once
as a fan-out and once serially, and records the size of every request the main
agent sent. The numbers and their command are in ROADMAP R111.

The probe changed one decision of #484. `delegate_many` takes one `acceptance`
for the whole plan, and it was re-run after every unit. That cannot be right for
a command about the plan as a whole, so it now briefs the children and only the
gate judges an application. It still is the gate when the project declares none.

## R111 - a stuck answer costs a child one answer

**What it does.** `child_run.run_child` runs a delegated agent and the reviewer
of a fan-out. An answer past `ANSWER_DEADLINE_S`, or a thinking model that spent
its allowance and said nothing (`errors.output_token_limit_from`, the main run's
own test), is continued once from the unanswered request with thinking off.
`child_guards` gives a child the main run's context guard, which it lacked, and
the advertised completion cap.

**Decisions worth stating.**

- *The deadline sits outside the client.* A child is not streamed, so its 300 s
  timeout covered a whole answer, and the OpenAI client resends a timeout twice
  without saying so. A test over a real socket holds this: two requests reach the
  server, not six, and both connections are closed.
- *The deadline is the old timeout's number.* A model that needs longer than
  300 s for one answer never got one here before either.
- *`Engine._run_agent` is left alone.* It recovers from the persisted session,
  which a child does not have. The test for a runaway is shared, the loop is not.
- *No `max_tokens` is invented.* A child sends the configured one or the
  advertised one; for a model with neither the provider decides, as before.

## R111 - one shell for the child, its claims and the gate

**What it does.** `exec_in_sandbox_dir` and `run_gate` run a command through
`shell_argv`, like the main agent's shell tool. Both used cmd.exe on Windows.

**Decisions worth stating.**

- *It was found by reading a child's requests.* One spent all 40 on a one-line
  edit: each `python -c` script of several lines came back `exit 0` and had not
  run. The same cut made a red gate of two lines green.
- *The gate moved too.* A claim is checked by running the child's command again,
  and in another shell single quotes alone make a true claim false.
- *Always bash, whatever `[shell].default` says.* Models write bash unasked. Git
  brings it on Windows, and without git there is no worktree to run in.

## R111 - a group's children run the gate they are judged by

**What it does.** `delegate_many` gives each child the command
`resolve_gate_command` chose: the project's `[fleet].gate`, else the brief's
`acceptance`, else the project default. The brief's command used to win for the
child and lose at the gate.

**Decisions worth stating.**

- *Measured before it was changed.* In two runs of ticket 374 the model answered
  for 22% and 23% of the time. Children running the full suite were 75% and 72%,
  and ten of those commands ended at the 300 s limit with nothing learned.
- *A command out of time is told so, not refused.* A child may have fixed the
  hang that stopped it, so running it again has to stay possible.
- *The environment is installed before the child starts.* The gate may be
  `uv run --no-sync ...`; in an empty environment children then spent their
  requests on installing the test tools by hand (`sandbox.prepare_child_env`).
- *Packages come from the project's own drive* (`sandbox.package_store`). uv
  links from a store on the same drive and copies from any other: two children
  at once took 13.3 s from another drive and 3.2 s from this one, and about
  8 MB each on disk in place of 390 MB. The store costs 400 MB and one slower
  first install, sits in the git directory, and is not used when uv's own store
  is on that drive already.

## R111 - an answer that repeats itself is cut off

**What it does.** `RepetitionWatch` sees each part of an answer while it streams.
When the last 2,000 characters are one fragment of at most 200, it raises
`RepeatedAnswer`. The main agent and `run_child` ask once more, from the request
that got no answer, with thinking off if it was on.

**Decisions worth stating.**

- *The text is judged, not the time.* The captured loop was a tool call: nothing
  was thinking and tokens kept coming, so neither older recovery could see it.
- *The rule was tried on real output first.* Of 460 logged answer parts it stops
  the loop, at character 2,200 of 48,721, and nothing else. No tracked file of
  this repository contains a stretch it would stop.
- *Real output can still repeat*, a long rule of dashes for one. That costs one
  more answer, and a second one ends the run with the fragment named.
- *A child streams now.* `StopRepetition` hooks the event stream, and that makes
  pydantic-ai stream the run. The spend is unchanged, except that an answer cut
  off is charged by what had arrived.
- *Only an exact repeat counts.* A model circling in new words is still left to
  the answer deadline and the token allowance.

## R111 - does it still load, answered without a model

`src/codingdude/load_check.py` reads every Python file git knows and lists what cannot load: a
file that does not parse, and an import of a module or name the project does not
have. It never imports anything, because importing runs the code. The price is
that it misses what only fails while running, such as `tools.gone`.

Callers compare before and after, so a project that was already broken, or code
this misreads, is never blamed on a run. `Engine._repair_load` hands new problems
back to the agent before the run counts as done: twice at most, and only once
when the first answer changed nothing. A repair that dies leaves the answer
standing and names what is broken (`RUN_FINISHED.load_problems`). `consolidate`
does the same comparison over a fan-out. There it marks the whole change not
accepted instead of taking one return back out: the broken file is usually one
that no specialist was given, so the generalist has to repair it.

Not covered: other languages, projects without git, and trees over 5,000 files.

## R111 - who may close a ticket

This replaces DE-6's `evaluator_blocking`, which held a release back in long-run
modes only. `release_ticket('done')` checks the step evidence, then asks
`ExecutionStore.close_objection`: the newest verdict about the whole ticket on
its newest attempt. A milestone's PASS does not count, and a PASS counts for the
files it graded: `content_tree` is git's tree id over a copy of the index, equal
before and after a commit. With no valid PASS the evaluator runs. NEEDS_WORK
returns its findings to the agent. NO_VERDICT, a failure, or a spent cap goes to
`ask_to_close`, a card only a person answers: `--yolo` does not, and an
unattended run keeps the ticket open.

The board's `update_ticket` tool and `PUT /planning/tickets/{id}` go through the
same objection. The endpoint answers 409 with the reason, and the panel sends
`override` once the user insists. A ticket that nobody claimed is the user's own
to tick off there. Overrides are kept as an evaluation with verdict OVERRIDDEN.

`ticket_execution.base_sha` is the commit at claim time and the evaluator diffs
against it. Attempts from before this have none, and are graded on what is not
committed. Turning subagents off does not turn the evaluator off: it is the check
on the work, not a helper with it.

## R116 - the tests that cover an edit run straight after it (#496)

**What it does.** `codingdude.covering` maps the files a change touched to the
test files that cover them, runs only those, and hands the result back with the
tool result the agent is already reading. Two seams call it:
`CoveringToolset` (a `WrapperToolset`, the shape `operator_files.py` uses)
wraps the main agent's toolsets in `Engine._assemble_agent`, and appends the
report to an `edited ` / `wrote ` tool result; `apply._apply_one` puts the same
report on the accepted `ApplyVerdict`, which `render_verdict` prints.

**Decisions worth stating.**

- *One graph, reused.* The map is the reverse closure of the module graph
  (`callgraph.import_targets_of`, the same per-file seam `build_module_graph`
  is built from) over the changed paths, filtered by `is_test_file`. No second
  dependency graph, no `impact_graph` call: the module graph already answers
  'who imports this' transitively.
- *A change reaches the tests of its dependents.* The closure is transitive,
  so editing one module also runs the tests of a module that imports it.
  Measured on this repo: `src/codingdude/engine.py` reaches 39 test files one
  hop out and 130 three hops out, which is why the run is bounded by
  `COVER_TIMEOUT_SECONDS = 120` rather than by counting files.
- *No covering test is a result, not a reason to run everything.*
  `cover_files` answers `no-covering-tests` naming the changed files and runs
  no command; the whole suite is never started from here.
- *The same tree is not run twice in a session.* The memo key is the workdir,
  the covering test paths and the (size, mtime) of every changed and covering
  file, capped at 64 entries; a hit returns the earlier report again with
  `cached=True`, keeping its original reason and saying in its header that the
  tree is unchanged since the last check.
- *argv, not a shell string*: `pytest_argv` answers the workdir's own `.venv`
  interpreter when it has one, else `uv run pytest -q <files>` when the workdir
  has a `pyproject.toml` AND `uv` is on PATH, else `sys.executable`, with
  `-m pytest -q <files>` named file by file.
- *Two defects found only on the real repo.* `covering_tests` resolves its
  workdir (a relative root made the JS import scan raise while relativising
  its files), and `callgraph._module_names` now also registers the name
  without a leading `src`/`lib`, so `from codingdude.apply import x` resolves
  against `src/codingdude/apply.py`. Before that alias the map found no test
  at all for any file of this repo.

**After the evaluator pass (deepseek-flash, verdict PASS with findings).**

- *`cover_files` never raises into a tool result.* A fault in the graph build
  (or anywhere else) comes back as a `reason == 'error'` report carrying the
  exception's type and text, logged at warning, instead of replacing the
  edit's tool result or leaving a landed patch without a verdict.
- *The non-pyproject path runs the workdir's own interpreter.* `.venv/Scripts/python.exe`
  on Windows and `.venv/bin/python` elsewhere were on PATH but never
  `sys.executable`;
  a missing `uv` now also falls through to that interpreter instead of a
  `spawn failed` capture rendered as an ordinary red report.
- *`_mtime_size` logs its OSError* at debug instead of swallowing it.
- *`pytest_argv` is a public function* so its argv is pinned by a test.

**Limits.** No test covers the `Engine._assemble_agent` wiring or
`apply._apply_one`'s call: `tests/test_covering.py` (20 tests) covers the map,
the run, the memo, the timeout handed to the runner, the argv choice, the
wrapper seam and `render_verdict`. A test that imports a module as
`from codingdude import covering` is not an edge of the module graph, which
names packages by their dotted module path.

**Measured on this repo, and the two fixes the numbers asked for.** A throwaway
worktree copy with its own `.venv` (`.scratch/probe496_phases3.py`): a harmless
edit to `src/codingdude/cli.py` (2 covering tests) cost **19.1 s**, and an edit
to `src/codingdude/tools.py` cost **128 s** (135 covering test files, timed out
at the 120 s cap). Composition of the cli.py edit: 3.37 s building the module
map, 15.74 s running two test files, 0.01 s everything else.

- *The map is kept and only a changed file is parsed again.* `covering.module_map`
  walks the tree (one stat per file), reuses the `(size, mtime, import targets)`
  of every file that did not move, parses only what moved, and keeps the result
  in memory and in `<cache>/codingdude/cover-map/<hash>.json` (`LOCALAPPDATA`,
  else `XDG_CACHE_HOME`, else `~/.cache`). `callgraph.import_targets_of` and
  `callgraph.module_names` became public so the per-file seam lives in callgraph
  instead of being copied. Measured: **0.06 s** per edit with the kept map,
  2.98 s for a cold one (a fresh checkout has no kept map).
- *The nearest tests run first and the rest are named.* `covering_order` sorts
  covering tests by hops from the changed file; `COVER_MAX_TEST_FILES = 10` of
  them run now, and `CoverReport.left_for_full_run` names the remainder in the
  tool result, headed `left for the full run (N covering test files, not run now)`.
- *A helper under `tests/` is not a test.* `is_runnable_test` drops
  `conftest.py`, `__init__.py` and any name without a test marker, so
  `tests/conftest.py` and `tests/fleet.py` left the 135-file list.
- *The workdir's own `.venv` interpreter now beats `uv run`* even when `uv` is
  present: uv's start-up was 2.7 s of every edit.

**What the review of that change found** (evaluator pass over the diff, one
major and three minors, each verified in the code before fixing):

- *A kept entry could outlive what it meant.* Targets were keyed on the file's own
  `(size, mtime)`, but they are resolved against the module index — so a file
  whose `import helpers` resolved to nothing kept that empty list after
  `helpers.py` was created, and a deleted module left phantom reverse edges. The
  cache now carries a digest of the file listing; a different listing re-parses
  the whole map. Pinned by `test_adding_a_file_re_parses_the_kept_map`.
- *The memo key covered only the tests that ran*, so a covering test added beyond
  the cap hit the memo and re-rendered a stale `left_for_full_run` list. The key
  now holds the whole ordered list.
- *A junk entry in the kept-map file raised `IndexError`* inside the map build and
  degraded the whole check to `reason == 'error'`. Entries are shape-checked on
  load, and the file's workdir is compared with `os.path.normcase` so two case
  spellings of one path cannot overwrite each other's map.

**Still over the limits after those fixes, and stopped there.** Final measurement
on the branch head, same throwaway copy: cli.py **16.0 s** cold (map 2.78 s) and
**13.8 s** with the kept map (map 0.06 s) — inside 15 s only once the map is
kept. tools.py **120.3 s** (map 0.12 s): the 10 nearest covering tests alone
outrun the 120 s cap (the nearest 1 costs ~2 s, 4 cost ~25 s), 123 covering
files left for the full run. So a file-count cap does not bound a hub module's
run: the cost is per test file, which a count cannot see.

**The budget replaces the count (second pass on #496).** A file count cannot see
what a file costs, so the 10-file cap still ran out the clock on `tools.py`. The
check is now priced in seconds and only runs when the agent has moved on.

- *A 30 s budget, as a setting.* `COVER_BUDGET_SECONDS = 30` is the default of
  `Config.covering.budget_seconds`, read from `config.toml [covering]
  budget_seconds`; `covering_toolset(..., budget_seconds=...)` and
  `cover_files(..., budget_seconds=...)` take it. `COVER_MAX_TEST_FILES` is gone.
- *What each test file cost last time is remembered.* Every per-file run's wall
  time is stored in `<cache>/codingdude/cover-times/<hash>.json` (same cache
  directory as the kept map, keyed on the normcased workdir path).
  `choose_tests(ordered, seconds, budget_seconds)` walks the covering tests
  nearest first, estimates an unknown file as the median of the known ones (or
  `ASSUMED_TEST_SECONDS = 6.0` when none is known), takes the files whose
  estimate still fits, and always takes the nearest one.
- *One pytest per test file, so a spent budget keeps what finished.* The files
  run in order, each as its own `run_captured` call; a nonzero exit stops at
  once and reports the failing node ids (`reason == 'failed'`). When the budget
  is spent the finished files are kept and the report reads `passed so far, N
  files left for the full run` (`reason == 'passed-so-far'`) — never "passed",
  "failed" or "timed out" for the run as a whole. `reason == 'passed'` is used
  only when every selected file ran and passed and nothing was left. There is no
  `timeout` reason any more.
- *Once per group of edits.* `CoveringToolset` only records the edited path in
  `pending`; nothing runs on the edit itself. The next non-edit tool call flushes
  the group and appends the report to that tool's result. `flush_covering`
  (called from `_finalize_run`, next to `_repair_load`) flushes whatever is still
  pending before the run returns, so a run that ends on an edit is still checked.
  Unchanged code is not tested again: the memo and the per-file timings both key
  on the (size, mtime) of every changed and covering file.

Still open, recorded not fixed: two concurrent edits of the same unchanged file
can both start a run (the memo has no in-flight reservation); a per-file run
that overruns the budget alone is killed at the cap and its file is reported as
left for the full run rather than as timed out; and a cold map still costs ~3 s,
because building one parses every file in the tree.

**After the review of the branch head, before it was squash-merged (evaluator delegate, one blocker + five suggestions).**

- *The setting reached one trigger and not the other.* `apply._apply_one` called
  `cover_files(workdir, files)` with no budget, so an accepted delegation's
  covering tests ran against the module default while the engine honoured
  `[covering] budget_seconds`. `apply_delegation(..., covering_budget=...)` and
  `_apply_one(..., covering_budget=...)` now take it, and
  `build_delegation_toolset._land` passes `config.covering.budget_seconds`.
  Pinned by `test_the_covering_check_after_an_apply_uses_the_runs_budget`.
- *"When the time is up" had no teeth for the first file.* The nearest file was
  given `COVER_TIMEOUT_SECONDS` (120) regardless of the budget, so a 30 s check
  could run 120 s. Every file now gets only what is left of the budget, rounded
  up (`math.ceil`) so a 30 s budget is 30 s and not 29; `choose_tests` still
  always takes the nearest file.
- *A lane run that ended on an edit was never flushed*: `_finalize_run` guarded
  the flush with `if lane is None`. The flush is unconditional (a lane routes
  its edits through the sandbox, so it has nothing pending and the flush costs a
  dict lookup).
- *`reason == 'memo'` replaced the report's own wording*: a memo hit now keeps
  the earlier reason and sets `cached=True`, so the header still reads "passed
  so far, N files left for the full run" followed by "unchanged since the last
  check, not re-run".
- *The reason vocabulary lived in three places*: `CoverReason` is a `Literal`
  and `_reason_for(failing, left)` is the one place the reason is decided.
- *`RunOutcome.covering` was typed `object | None`*: it is `CoverReport | None`
  and `engine` imports `covering` at module level.
- *`[covering]` was missing from the generated `config.toml`*: the default file
  now carries the section with a commented `budget_seconds = 30`. The `.venv`
  script directory is computed once (`_venv_bin`), and a filler assertion in
  `test_covering_budget.py` was replaced by a real one.
- Not changed, recorded: `CoveringToolset.call_tool` recognises a successful
  edit by the tool names and the `edited `/`wrote ` prefixes; a rename of either
  would silently record nothing. `validate_budget_seconds` repeats the guard
  shape of `validate_max_parallel` because the message and the bound differ.

**The map build is charged to the same 30 s (2026-12-31, third pass on #496).**
The measured check cost 20 s+ on a small file because the module map was built
*before* the deadline started: `src/codingdude/cli.py` came in at **22.55 s**
(map 3.35 s) and **36.64 s** (map 6.37 s) against a 20 s limit. `_cover_files`
now sets `deadline = _now() + budget_seconds` before `covering_order` builds the
map, and hands `choose_tests` only `max(0.0, deadline - _now())` - so a cold map
is paid for out of the budget, the nearest covering file still always runs, and
every file's own timeout stays whatever is left (`math.ceil`). Pinned by
`test_the_map_build_is_charged_to_the_same_budget` (a 25 s map leaves the
nearest file 5 s, not a fresh 30). Two count assertions in `test_covering.py`
now freeze `_now` so the map costs 0 there and the 5-files-in-30 s arithmetic
still holds.

## 338 - summaries a model writes

`memory_summary.summarise_while_idle` runs after each compactor sweep and turns
the plain digest (`digest_of`, both ends of the text) of `thinking`, `text` and
`tool-return` entries into a headline and a few sentences. `digest_by` names the
model, `plain` marks an entry the model had its chance at, NULL is still to do.
Only the digest and subject change; `replace_digest` has no counterpart for the
original.

`local_model` decides whether to ask at all: a loopback endpoint, the model of
the newest run, 1 to 15 minutes after that run ended, and nothing running. After
that window the server may have unloaded it, and asking would load it again under
whatever uses the graphics card by then. A run that starts cancels the pass. The
server process asks the endpoint how thinking is turned off first: without that,
Qwen4 spent the whole answer thinking on 4 of 12 entries, and with it all 12 real
entries were summarised in 1.3 to 5.1 s each.

Each entry is summarised by itself. Several tool calls are not folded into one
entry, because the stub in the conversation points at one original.

## R116 - what a month of traces cost (#502)

Nine thousand seven hundred seventy-four tool calls over 2026-12-01..31 were
clustered by cause (a script in the gitignored `.scratch`, not kept). Eight
fixes, one seam each:

**The covering check reaches the agent.** `RunOutcome.covering` had no consumer:
`_finalize_run` flushed the report after the model had already answered. `Engine._covering_feedback` (called from `run`, before finalize) flushes the pending group there, feeds a `failed` report back as the agent's next turn for up to `MAX_COVERING_ROUNDS`, and keeps the last report. A round that ends with no further edit keeps the failing report instead of losing it to a `None` flush. `_finalize_run` flushes only when nothing was handed to it. A JS/TS covering test gets the repo's own runner (`covering.test_argv` -> `js_test_argv`: `npx --no-install vitest run` or `jest`, chosen from `package.json`), never pytest; vitest/jest fail lines are parsed by `_JS_FAIL_RE`. `_reason_for` takes what actually `ran`: no file finished inside the budget is `no-test-finished`, not `passed-so-far`.

**The shell says what it is.** `shell` had no docstring, so the model never saw it was PowerShell: 53 bash-isms in the window. The docstring names PowerShell, `Select-String`/`-Tail`/`-replace` for grep/head/tail/sed, `.scratch` for longer Python, and the timeout. `MAX_SHELL_TIMEOUT_SECONDS` (1800) caps the argument; a sleep over `MAX_SHELL_SLEEP_SECONDS` (30) is refused by `sleep_seconds` with a `ModelRetry` pointing at `wait_for`. `run_captured(keep_partial=True)` returns a killed command's output as `Captured(code=-1)` (the old `None` contract stays for every caller that did not ask), and the shell tool returns it.

**Waiting has a tool.** `wait_for(pid=|ci=)` in the shell toolset polls the process registry or `gh run view` every 5 s and returns the moment it ends; a timeout says what is still running and kills nothing. 140 polling calls cost 584 minutes.

**Subagents.** A child `Agent` gets `TOOL_RETRIES` (5, `run_pipeline`), the main agent's budget, not pydantic-ai's default of 1. `run_child(seen=...)` keeps the transcript; on `UsageLimitExceeded` the delegation returns `said_so_far(seen)` - the last text the child produced - instead of an empty abort.

**Reads.** `ReadDedupToolset` (`src/codingdude/read_dedup.py`) memoises `read_file`/`list_dir`/`grep`/`glob`/`find_definition` by name and args for 120 s, forgets everything on any other call. One turn emitted 1485 identical `read_file` calls in 3 s.

**Two smaller ones.** `security.scan_source` skips B101 for `.scratch/` the way it already did for tests (30 of 59 refusals were `.scratch` probes); every other bandit and semgrep rule still applies there. `write_file`, `edit_file` and `edit_symbol` docstrings say to keep one call under 30 KB (199k-char truncated edits arrive as invalid JSON).

## R116 - the duplicate-read memo under concurrency (#502 follow-up)

`ReadDedupToolset` (`src/codingdude/read_dedup.py`) remembered a read only after
it answered, so twenty identical `read_file` calls issued in one response all
found an empty memo and all ran. It now holds the running read as one task per
key, and every later identical call awaits that task; the answer is remembered
only if the epoch the read started in is still current. Any non-read-only call
bumps the epoch, clears the memo and drops the in-flight entries, so a read that
was running across an edit is neither remembered nor joined. Two tests in
`tests/test_read_dedup.py`: twenty concurrent identical reads cost one real read,
and a read straddling an edit is not remembered. `_end_tree` in
`src/codingdude/tools.py` lost a second copy of its body that sat after the return.

## R118 - the full suite in parallel (#503)

The gate ran pytest serially: the last recorded full run on main took 1,123 s
(18:43, 2,465 passed). One runner now owns the invocation:
`tools/gate_pytest.py`, run by both `gates.bat` and CI's Tests step, so the
worker count has one definition (`DEFAULT_WORKERS = '4'`) and one override
(`PYTEST_WORKERS`; CI passes the GitHub repository variable of the same name
straight through, so an unset one arrives as `''` and keeps the default).
`PYTEST_WORKERS=0` keeps pytest-xdist's own serial mode, and a value that is not
a non-negative integer is refused by name before pytest starts. The whole suite
gets `-n <workers>`; named test paths get none, so the iteration loop
(`gates.bat tests/test_x.py`) still runs in one process, where xdist's start-up
would cost more than a few tests save. `pytest-xdist` is a dev dependency and
`uv.lock` was re-locked with it; `tests/test_gates_parity.py` pins that both
gates run this runner and restate no worker count, and that no live doc states a
different one.

Measured on the final tree with 4 workers, three runs of the same code:
2476 passed, 1 skipped in 556.8 s, 577.2 s and 729.3 s (test time 553 s, 574 s,
726 s); peak working set across the whole pytest process tree was 3,107, 2,905
and 2,543 MB. Serial collect on that tree is 2,477 tests - 2,468 on main plus
the nine new tests - and the collected node id set under `-n 4` equals the
serial set on a seeded project.

One test clashed with the workers, and the race was in the test, not in the code
under test: `test_consolidation.test_spend_is_charged_once_and_to_the_child_that_spent_it`
compared the per-child spend in `DELEGATION_STARTED` order, but the two fan-out
children start concurrently (`max_parallel` 2), so that order is a race. It now
matches each charge to the task that spent it, which is the claim the test
exists for.

Observed, not resolved: in 3 of 8 measured full runs the pytest process printed
its summary and then stayed alive rather than exiting (the harness killed the
tree 45-90 s later; the suite result was green each time). A linger would burn
CI's 30-minute job cap instead of failing it. It is recorded here as open.

## R118 - closing on the graded copy, and a same-size edit git can see

`content_tree` copied the index with `shutil.copyfile`, which stamps the copy
with the current time. Git re-hashes an index entry only when the entry's mtime
is at or after the index FILE's mtime (the racy-git guard), so a copy newer than
every entry trusted the stale stat cache and missed a same-size edit. It now
uses `shutil.copy2`, keeping the real index's mtime. The timing was probed on
this machine (file mtime, re-add, index mtime all in one past second):
`copyfile` missed the edit 5 of 5 runs, `copy2` saw it 5 of 5.
Test: `tests/test_ticket_closing.py::test_content_tree_sees_a_same_second_same_size_edit`.

`evaluate_work` takes optional `branch` / `worktree` and passes whichever was
given on as `copy` to the evaluator (both at once is refused before any pass).
`close_objection` compares the files of the copy that was graded: when the
latest PASS record carries a `graded_workdir` other than the session workdir,
it compares `content_tree(graded_workdir)` computed now, not the caller's
session tree; records without `graded_workdir` keep the old path.
Tests: `tests/test_evaluator_tree.py`, `tests/test_graded_copy_closing.py`.

A write delegation refuses the session's own workdir: `existing_worktree` with
the session's absolute path and `branch_worktree` with the branch checked out
here both resolved to the session tree, so a coding child would have edited it
directly. The check runs inside the `with copy_cm` block, before the brief and
before any model spend, and only when a `branch` or `worktree` was named: the
no-git fallback of `delegation_worktree` still yields the session workdir
unisolated, and must stay reachable (its child is refused at exec instead).
Tests: `tests/test_delegate_branch.py` (three new).

CI flake `tests/test_memory_compactor.py::test_the_server_loop_compacts_without_anyone_awaiting_it`:
the poll broke on the first archive row, but `sweep_history` stubs newest-first
in one transaction per message, and the assertion reads the oldest message
(index 0), written last. Under a loaded four-worker run the task was cancelled
between. The poll now waits for the stubbed payload itself; both assertions are
unchanged. Proven with a slow `compact_message` monkeypatch: the old poll fails
on the payload assertion, the new poll passes.

Recorded baseline, same tree (branch codingdude/r118-followups, 2,511 tests): 4 workers - 2,510 passed,
1 skipped in 518.6 s; serial (`PYTEST_WORKERS=0`) - 2,510 passed, 1 skipped in
1197.2 s. Same counts both ways. The earlier 2,482-node collect figure predates
tests added on this branch; on `7c26cfe` the collected set is 2,507 and the
reported total is 2,507 (CI: 2,504 passed + 3 skipped, where docker and node are
absent; locally 1 skipped).

Two gate tests asserted the DEFAULT worker count by calling `gate_argv([])`,
which reads the ambient environment: with `PYTEST_WORKERS=0` exported (the
serial run above) both failed. They now pass an explicit empty env; production
code was already right (`DEFAULT_WORKERS = '4'`).

## R118 - the evaluator's copy and the consolidation diff (#499 follow-ups)

`WorkEvaluator._resolve_copy` tried an existing worktree directory before a
branch, so a branch name equal to `.codingdude-worktrees/<name>` graded the
directory's branch instead. An absolute path still names a worktree; otherwise
the branch wins when the ref exists. `test_copy_grades_the_copy_and_names_it` was
tautological (it checked out the branch in the session workdir, so the copy WAS
the session workdir); it now grades a branch whose worktree is a separate tree,
and `tests/test_evaluator_copy_resolution.py` pins the collision.
`tests/test_delegate_branch_edit.py` is the end-to-end case the ticket asked
for: a child on branch `feature` edits a file that exists only on that branch
and the envelope names the branch. `tests/test_consolidation.py` pins that the
assembled diff reaches the consolidation grader inside `_DIFF_CAP` and that an
empty assembled diff is refused without spend.

R118 fix round 2 (2026-01-02) — five defects the last round's evaluator and the user named:

- **#506 (evaluator NEEDS_WORK)** — `cleanup_created_sandboxes` compared a copy with `main`, so a copy cut from a `codingdude/...` branch read as "unmerged" the moment it existed and was never removed. `build_sandbox_toolset` now records the commit each copy started from (`metadata['copied_from']`) and `_copy_inspection(sandbox, base)` compares against that base: no uncommitted work and no commits since the base, and the copy is removed. `out_of_project_copy` tokenised with `command.split()`, so a quoted path with spaces slipped through; it now tokenises quote-aware with `shlex.split(..., posix=False)` (backslashes preserved for Windows paths), stripping surrounding quotes and falling back to `split()` on a tokeniser error. Tests: `tests/test_sandbox.py`, `tests/test_shell_waste.py`.
- **#514 (evaluator NEEDS_WORK)** — the test pinned `-n 4` while the gate reads `PYTEST_WORKERS`, and the more-than-5-files workers path armed no watchdog. `tools/gate_changed.py` now hands the workers run `gate_pytest.Watchdog(gate_pytest.linger_seconds())` like the full suite, and the test asserts `gate_pytest.workers()`. Tests: `tests/test_gate_changed.py` (12 passed with the variable set and unset).
- **#519** — every `delegate` child shared the parent's `ctx.usage` accumulator, so two delegations in one turn divided one 40-request budget and the first to reach the limit aborted the other. `delegate` now gives each child its own `RunUsage` (`child_usage_limits` from zero, so request_limit = `max_requests`), offers it the *remainder* of each session ceiling (`fanout_share(ctx.usage_limits, ctx.usage, 1)` — an absolute limit on a counter that starts at zero would let a child spend the whole ceiling on top of the session's own spend; two siblings in one turn each take the remainder as they find it, so a concurrent pair can still overshoot: noted as a ceiling in the code), and adds the child's spend to the run's accumulator in a `finally` (`ctx.usage.incr`); a session at its ceiling refuses before any spend (`budget-exhausted`). The abort message for that case now says how many requests the session had left. Fan-out children keep their own accumulators and their share of the session's remaining request budget, now capped by `max_requests` as well. Tests: `tests/test_delegation_budget.py` (two concurrent children each spend their own 3, the run accumulator holds both; a looser session limit no longer shrinks the budget).
- **#520** — a coder job returned `@@ -1,756 +1,766 @@` for a ten-line change. Cause, measured: a child has a shell (`exec_in_sandbox`), and on Windows any text-mode write there (`python -c open(p,'w')`, PowerShell `Set-Content`/`>`) converts every LF to CRLF (probe: `python -c "open('t.txt','w').write('a\nb\n')"` wrote `b'a\r\nb\r\n'`), so `git diff` reports every line replaced. Fixed at both ends: `coding_brief_prompt` tells the child to write files only with `edit_file`/`write_file`, and `_restore_base_endings` (called first in `_worktree_patch`) rewrites a changed file back to LF when its base blob had no CR, the copy is wholly CRLF and has no bare LF. Tests: `tests/test_delegation_endings.py`.
- **Project rule (user):** if the user's text already approves a push or merge, do not ask again (project note 34).

## R118 - the short route for small changes (#507)

- **Who decides.** `short_route.measure` reads `git diff --numstat` between the published main branch and `content_tree` (committed, uncommitted and new files). The model cannot state a size. One limit set: `MAX_FILES`, `MAX_LINES`; tests and documents for people are free, risky paths never qualify.
- **What is skipped.** The recorded two-axis review before a push, and by instruction the design round and milestone grading. Not skipped: the user's consent to a push, the evaluator's PASS to close a ticket, the full suite on the pull request.
- **Why a pass is tied to content.** `finish_small_change` stores the tree that passed; `push_objection` compares it with the commit to push and measures again, because the base or the branch may have moved. Compiled files the check leaves behind are ignored on both sides.
- **Which check.** A declared `[fleet].gate` or `gates.bat`. The convention for a Python or npm project is its whole suite, so there the covering tests run instead; every directly related test must have finished.
- **False positives** cost one normal review, never a blocked change.
