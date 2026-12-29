# CodingDude - a personal coding agent.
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
"""UI smoke gate: render the running app and walk its panels.

Covers the part of R59 that tests cannot reach — no vitest file imports App.jsx,
so a moved component that renders nothing is invisible to `npm test`. This
drives the real bundle in Chromium and fails on: a render crash reaching
ErrorBoundary, an uncaught page error, an unexpected console error, a missing
panel, a catalogue panel missing from the gate's own table, a non-OK
/api/sessions response, any /api/ response with a 5xx status, a panel showing
the "could not load this tab" banner (#231), or — when the workspace has a
session — a panel still showing the "select a session" placeholder (the #228
symptom). Designed console noise (the auth-cookie 401) is reported, not fatal.

The walk (R59 P4: the dock shell is the only shell): it records the five preset
panels' geometry (recorded, not asserted), then opens every remaining catalogue
panel (fourteen through the command palette, Waterfall by clicking its row in
the sidebar's panel list - R64) and checks it renders, and finally that Monaco reflows
with its container: the window is narrowed and restored and the editor must
narrow with it and come back. Last, the R88 #331 closed-path View probe
(`view_layout`): the user's saved no-editor layout is seeded, Artifacts is
closed, a wireframe card's View deep-link is clicked, and the placement/belt/
scroll contract is asserted — a report without `view_layout` (no emitted
artifact card in this session) exempts the step, present-without-ok is a
defect. Nothing is hidden or moved, so
`renderer: 'always'` — which only matters for a hidden panel — is not what this
exercises. The hidden-then-revealed variant is NOT covered — see
`_monaco_reflow` for why the dock cannot hide a panel without UI it has not
been given yet, and do not describe this gate as covering it.

The 5xx and banner checks are what make a broken data tab fail here: a tab that
cannot load renders its own error text, which is neither the placeholder nor a
console error, so neither of those alone would catch it.

It does not judge what a tab says beyond that: `chars` is recorded per tab and
`--shots` writes one screenshot per tab for a human to glance at.

Usage (server must already be running; default http://127.0.0.1:8765):

    uv run python tools/ui_smoke.py
    uv run python tools/ui_smoke.py --shots .scratch/shots
    uv run python tools/ui_smoke.py --base http://127.0.0.1:8765 --shots .scratch/shots

Exit code 0 = every check passed. 1 = at least one failed. Requires the
`playwright` dev dependency and `playwright install chromium`.

Note: `tools/` is outside the repo's mypy scope (`[tool.mypy] packages =
["codingdude"]`); ruff covers it via gates.bat, so this file is linted by CI
convention, not type-checked.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

# `playwright` is imported inside `run()` rather than here: this module's
# browser-free parts (`verdict`, `_panel_banner_selector`, `_no_readme_reason`,
# `catalogue_panels`, the panel tables) are what `tests/test_ui_smoke_verdict.py`
# exercises, and a module-level import would make that file skip — silently
# unproving the gate's failure branches — on any checkout without the dev extra.

# R59: the dockable shell's panels, as (data-panel attribute → tab title).
# The attribute is the seam the shell puts on each panel root, so the gate can
# assert a panel is really on screen rather than trusting the tab bar.
# The five preset panels are walked as tabs; the remaining fifteen are opened
# in `_walk_dock` — fourteen via the command palette, Waterfall via the
# sidebar's panel list (R64) — so every panel openable remains the
# exit criterion. (R59 P4: this is the only shell; the classic sixteen-tab
# DockPanel and its walk were retired.)
DOCK_PANELS = {
    "nav": "Projects & sessions",
    "explorer": "Explorer",
    "editor": "Editor",
    "chat": "Chat",
    "diff": "Diff",
    "graph": "Graph",
    "planning": "Planning",
    "artifacts": "Artifacts",
    "notes": "Notes",
    "renders": "Renders",
    "terminal": "Terminal",
    "output": "Output",
    "waterfall": "Waterfall",
    "trace": "Trace",
    # R100: the OTel spans panel; the UI walk opens it through the palette
    # (`show:otel`), so it belongs in the catalogue the gate walks.
    "otel": "OTel Traces",
    "cost": "Cost",
    "memory": "Memory",
    "mcp": "MCP",
    "config": "Settings",
    "standards": "Standards",
    "processes": "Processes",
    # R103 #377: the architecture map. Homonym warning for the gate: the *Graph*
    # panel's banner is the call graph, this one is floorplan's map.
    "map": "Architecture map",
}
PLACEHOLDER = "Select a session to see diffs, files, cost and trace."
# The panels the default preset mounts on boot (catalogue.ts DEFAULT_PRESET);
# every other catalogue panel is opened via the command palette during the walk.
PRESET_PANELS = {"nav", "explorer", "editor", "chat", "diff"}
# R64: this panel is opened by clicking its row in the sidebar's panel list
# instead, so the gate proves that click path too. The palette walk skips it:
# an open panel's command is "Hide", so the palette step would run no command
# and the walk would keep passing on the sidebar-opened tab - proving nothing
# about the palette path for this panel.
SIDEBAR_PROBE_PANEL = "waterfall"
# The panel's own error banner (#231): present means the panel's fetch failed.
# The walk joins this attribute to a panel id via `_panel_banner_selector`.
POLL_ERROR_SELECTOR = "[data-poll-error]"
# The crash boundary's own attribute (chrome/ErrorBoundary.jsx). A *text* scan
# for its heading false-positived on any session whose chat carries a pasted
# crash trace - the gate read the user's own paste as a live crash and never
# reached a single assertion. The marker is structure, not prose.
CRASH_SELECTOR = "[data-ui-crash]"
REPO = Path(__file__).resolve().parents[1]
CATALOGUE_TS = REPO / "frontend" / "src" / "workspace" / "catalogue.ts"
# Console errors that are the app working as designed, not defects: the boot
# probes the auth cookie first and logs the 401 before falling back to
# authLocal(). Anything else on the console fails the gate.
BENIGN_CONSOLE = ("the server responded with a status of 401",)
# Resource-load failures are reported, not fatal on their own: the browser logs
# one for every non-2xx fetch, and the real verdict comes from the 5xx response
# hook and the tab's own error banner below — not from this string.
NETWORK_NOISE = "Failed to load resource"


def catalogue_panels() -> dict[str, str]:
    """Panel id → title as declared in the dock catalogue, so DOCK_PANELS cannot drift."""
    text = CATALOGUE_TS.read_text(encoding="utf-8")
    # Only the PANELS array declares panels. P3 added a PRESETS array whose
    # entries carry `{ id: 'default', title: 'Default', … }` in the same file —
    # parsing the whole file would count presets as panels.
    start = text.index("export const PANELS")
    end = text.index("export function panelSpec", start)
    pairs = re.findall(r"\{ id: '([^']+)', title: '([^']+)'", text[start:end])
    return dict(pairs)


def run(base: str, shots: Path | None, workdir: str) -> tuple[dict, int]:
    report: dict = {
        "base": base,
        "workdir": workdir,
        "tabs": {},
        "console_errors": [],
        "page_errors": [],
        "api_5xx": [],
    }
    if shots:
        shots.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 950})
            page.on(
                "console",
                lambda m: report["console_errors"].append(m.text) if m.type == "error" else None,
            )
            page.on("pageerror", lambda e: report["page_errors"].append(str(e)))
            # A 5xx on any /api/ route is a server-side failure the UI cannot
            # paper over, however gracefully it renders — gate on it directly.
            page.on(
                "response",
                lambda r: report["api_5xx"].append({"url": r.url, "status": r.status})
                if "/api/" in r.url and r.status >= 500
                else None,
            )
            _walk_dock(page, report, base, workdir, shots)
        finally:
            browser.close()

    return report, verdict(report)


def _record_sessions(page, report: dict, base: str, workdir: str) -> None:
    """Whether the workspace has a session: the placeholder check needs to know."""
    sessions = page.request.get(f"{base}/api/sessions?workdir={quote(workdir)}")
    if not sessions.ok:
        report["sessions_error"] = f"GET /api/sessions -> {sessions.status}"
        report["sessions"] = None
    else:
        report["sessions"] = len(sessions.json())


def _dock_tab(page, title: str):
    """The dockview tab whose label is exactly `title` (substring matching is a
    trap here: 'Diff' is also a word inside the Diff panel's own body)."""
    for tab in page.locator(".dv-default-tab").all():
        if tab.inner_text().strip() == title:
            return tab
    return None


def _activate_tab(page, title: str) -> bool:
    """Click the dock tab labelled `title`; `False` when the dock has no such tab.

    Activation *is* the state a probe depends on (#333 for Explorer, #372 for
    Editor), so it is named once instead of spelled as `if tab is not None:
    tab.click()` in each caller. The caller decides whether a missing tab is a
    finding or an exemption — this reports, it does not judge.
    """
    tab = _dock_tab(page, title)
    if tab is None:
        return False
    tab.click()
    return True


def _panel_banner_selector(panel_id: str) -> str:
    """A panel's own error banner, whether it *is* the panel root or nested in it.

    `Locator.locator()` matches descendants only, which is a trap here: some
    panels render the banner as the panel root itself (`data-panel` and
    `data-poll-error` on the same div), so a scoped descendant search finds
    nothing and reports the failing panel as clean. The comma is an "or" —
    either shape, and still nothing belonging to another panel.

    The descendant form is the live shape: the store-backed panels
    (`TopicPanel` in workspace/panels.jsx) render their banner *inside* the
    `data-panel` root. The root form is kept so a future or self-fetching
    panel that mounts the banner as its whole body is still caught, and so
    the historical regression cannot quietly come back by dropping the
    alternative.
    """
    return (
        f'[data-panel="{panel_id}"]{POLL_ERROR_SELECTOR}, '
        f'[data-panel="{panel_id}"] {POLL_ERROR_SELECTOR}'
    )


def _banner_text(banner) -> str | None:
    """The banner's text, or `None` when no banner is there.

    Presence, not presence-with-text: an empty banner still means the fetch
    failed, and `""` is falsy, so a plain `inner_text()` would report that panel
    as clean — the same class of blind spot as the scoped search this file fixed.
    """
    if banner.count() == 0:
        return None
    return banner.first.inner_text().strip() or "(banner present, no text)"


def _wait_for_tree(page, timeout_ms: int = 15_000) -> bool:
    """Wait for the explorer's file rows, which arrive after the session does.

    `FileTree` renders a placeholder — "no session" until the session id binds,
    then "loading…" until `/sessions/{id}/tree` resolves — and the file buttons
    (the ones carrying `title`) exist only once the tree is in hand. So a fixed
    settle in the walk is a race, and it was observed one: a run recorded 17
    chars for Explorer, which is "Explorer" plus the "loading…" placeholder, i.e.
    the session had bound and the tree fetch was still in flight. The Monaco step
    then reported that as a missing `README.md` — a false red about a missing file
    rather than a slow fetch. Bounded wait; the caller still reports a real miss.
    """
    tree = page.locator('[data-panel="explorer"] button[title]')
    try:
        tree.first.wait_for(timeout=timeout_ms)
    except Exception:  # a missing tree is a finding, not an exception
        return False
    return True


def _walk_dock(page, report: dict, base: str, workdir: str, shots: Path | None) -> None:
    """R59: the dockable shell — the only shell since P4 retired the classic one."""
    declared = catalogue_panels()
    if not declared:
        # The catalogue is the source of truth for how many panels exist. An
        # empty parse means the regex no longer matches the file, so every count
        # below is meaningless — say that rather than falling back to a number
        # the walk agrees with by construction. (A *missing* catalogue raises out
        # of `catalogue_panels()`: a broken checkout should be loud, not a
        # diagnostic.)
        report["panel_drift"] = {"_catalogue": "catalogue.ts parsed to no panels"}
    else:
        drift = {
            pid: {"smoke": title, "catalogue": declared.get(pid)}
            for pid, title in DOCK_PANELS.items()
            if declared.get(pid) != title
        }
        if drift:
            report["panel_drift"] = drift
    # The expected count comes from the catalogue, not from DOCK_PANELS: a
    # `DOCK_PANELS` list compared against itself cannot notice a panel the
    # catalogue added. (It is not literally unfailable — a stale extra entry in
    # `DOCK_PANELS` finds no tab and so fails the count — but it cannot see the
    # other direction.) A catalogue panel missing from `DOCK_PANELS` is not
    # recorded as `panel_drift` either — that dict names mismatched titles and
    # does not look in the other direction — so it fails the run as a count
    # mismatch instead.
    if declared:
        report["expected_entries"] = len(declared)

    page.goto(base, wait_until="domcontentloaded", timeout=60_000)
    page.locator(".dv-default-tab").first.wait_for(timeout=30_000)
    page.wait_for_timeout(1500)
    if shots:
        page.screenshot(path=str(shots / "dock-00-boot.png"))

    _record_sessions(page, report, base, workdir)

    if page.locator(CRASH_SELECTOR).count() > 0:
        report["crashed"] = "on boot"
        return

    # Recorded, and waited for: an empty Explorer panel otherwise reads as a
    # missing file when it is a session fetch still in flight.
    report["tree_ready"] = _wait_for_tree(page)

    # R64: the sidebar's panel list is the dock shell's only always-visible
    # catalogue of panels, so its click path is a gate criterion, not a
    # nicety. The row lives inside the nav panel; the probe requires the panel
    # body to mount (data-panel exists), not just the row click to succeed.
    try:
        page.locator(f'[data-panel="nav"] [data-panel-row="{SIDEBAR_PROBE_PANEL}"]').first.click()
        page.wait_for_timeout(1500)
        report["sidebar_panel_open"] = {
            "panel": SIDEBAR_PROBE_PANEL,
            "opened": page.locator(f'[data-panel="{SIDEBAR_PROBE_PANEL}"]').count() > 0,
        }
    except Exception:  # the gate reports the miss, it does not raise
        report["sidebar_panel_open"] = {"panel": SIDEBAR_PROBE_PANEL, "opened": False}

    # R65: run before the palette walk opens more panels — after it the chat
    # column may share its group with a palette-docked tab and its bounding
    # box is the wrong thing to measure.
    _panel_resize(page, report)

    found = 0
    # The preset panels first (their tabs exist on boot); the rest are opened
    # through the command palette (P3) so the walk proves two exit criteria —
    # every catalogue panel can actually be opened, and the non-drag path
    # (tech design §4.6, REQ-5) really works.
    for panel_id, title in DOCK_PANELS.items():
        if panel_id not in PRESET_PANELS and panel_id != SIDEBAR_PROBE_PANEL:
            page.keyboard.press("Control+Shift+P")
            box = page.locator("[data-palette-input]")
            if box.count() == 0:
                report["tabs"][title] = "MISSING"
                continue
            box.first.fill(f"Show {title}")
            page.wait_for_timeout(100)
            page.keyboard.press("Enter")
            page.wait_for_timeout(1500)  # data panels fetch on mount
        tab = _dock_tab(page, title)
        if tab is None:
            report["tabs"][title] = "MISSING"
            continue
        found += 1
        tab.click()
        page.wait_for_timeout(700)
        crashed = page.locator(CRASH_SELECTOR).count() > 0
        # `data-panel` is the attribute the shell puts on each panel root — the
        # tab bar saying "Chat" proves a tab exists, not that its body rendered.
        panel = page.locator(f'[data-panel="{panel_id}"]')
        present = panel.count() > 0
        first = panel.first if present else None
        box = first.bounding_box() if first else None
        text = first.inner_text() if first else ""
        # Many panels are mounted at once under this layout, so a page-wide
        # locator reports whichever banner it finds first for every panel — a single
        # failing Diff fetch once labelled every panel as failing. Scoping is
        # only half the job: see `_panel_banner_selector` for why the search has
        # to match the panel root as well as its descendants.
        banner = page.locator(_panel_banner_selector(panel_id))
        report["tabs"][title] = {
            "crashed": crashed,
            "placeholder": PLACEHOLDER in text,
            "poll_error": _banner_text(banner),
            "chars": len(text),
            # Recorded, not asserted: the pinned columns land approximate because
            # each `setSize` redistributes the remainder, so asserting a width
            # here would only generate flakes. The geometry numbers quoted in
            # RESCUE/code-design/ROADMAP come from these recordings.
            "width": round(box["width"]) if box else None,
            "visible": bool(box and box["width"] > 0 and box["height"] > 0),
        }
        if shots:
            page.screenshot(path=str(shots / f"dock-{panel_id}.png"))
        # Recorded and walked on. A crash used to end the walk here (#380), so a
        # single broken panel hid every panel after it: the Memory crash meant
        # `mcp`, `config`, `standards`, `processes` and the architecture map
        # were never opened and the run reported 17 of 22 panels as if that
        # were the whole catalogue. One finding must not mask the rest.

    report["tab_count"] = found
    if not report.get("crashed"):
        _monaco_reflow(page, report, shots)
        # Last: it seeds a layout and reloads the page, which discards any
        # per-panel state the walk above established.
        _view_layout(page, report, shots)


def _panel_resize(page, report: dict) -> None:
    """R65: a column must widen by dragging its sash — from off-centre.

    dockview's sash is a 4px element with no hit-area expansion for fine
    pointers (its stylesheet only expands the touch case), and the resting
    colour this app maps to --ss-border is invisible on the dark theme — in
    use that read as "the chat column is not resizable". index.css adds a
    ±4px transparent skirt around the bar, so the drag below starts 5px off
    the sash centre: outside the bare 4px element, inside the expanded hit
    area. Without the skirt the mousedown lands on the panel body, nothing
    drags, the width does not change, and the gate goes red — which is the
    regression this step exists to catch (the drag itself was probed working
    first: .scratch/probe_chat_resize.py, 384 → 280 → 480, persisted).

    Chat is the panel the request named; the sash it shares with the editor
    column is the same mechanism every column uses, so one probe covers the
    affordance without walking all splitters.
    """
    tab = _dock_tab(page, "Chat")
    if tab is not None:
        tab.click()  # its group may hold a palette-docked sibling by now
        page.wait_for_timeout(300)
    chat = page.locator('[data-panel="chat"]')
    before = chat.first.bounding_box() if chat.count() else None
    if not before:
        report["chat_resize"] = {"resized": False, "reason": "chat panel not found"}
        return
    sashes = [
        b
        for b in (page.locator(".dv-sash").nth(i).bounding_box() for i in range(page.locator(".dv-sash").count()))
        # A vertical bar (4px wide) at or left of the chat column's left edge;
        # the rightmost such bar is the editor/chat divider.
        if b and b["width"] < 20 and b["x"] <= before["x"] + 5
    ]
    if not sashes:
        report["chat_resize"] = {"resized": False, "reason": "no sash left of chat"}
        return
    sash = max(sashes, key=lambda b: b["x"])
    x = sash["x"] + sash["width"] / 2 + 5  # off-centre on purpose — see above
    y = sash["y"] + sash["height"] / 2
    page.mouse.move(x, y)
    page.wait_for_timeout(150)
    page.mouse.down()
    for step in range(1, 13):  # 120px left, in steps so the sash logic follows
        page.mouse.move(x - 10 * step, y)
        page.wait_for_timeout(30)
    page.mouse.up()
    page.wait_for_timeout(600)
    after = chat.first.bounding_box()
    report["chat_resize"] = {
        "width_before": round(before["width"]),
        "width_after": round(after["width"]) if after else None,
        # Half the drag distance, not all of it: the editor column and the
        # remainder absorb part of the move, so an exact delta would flake.
        "resized": bool(after and after["width"] - before["width"] >= 60),
    }


def _no_readme_reason(report: dict) -> str:
    """Why the README opener was missing — four causes, four messages.

    All four fail the run (the check did not run), but they are not the same fact
    and the report should not guess: the sessions endpoint may have failed
    outright, a workspace with no session has no tree to render by design, a
    bound session whose fetch never landed is slow, and a rendered tree without
    README.md means this workdir cannot host the check.
    """
    if report.get("sessions_error"):
        return (
            f"{report['sessions_error']}, so it is unknown whether this workspace "
            "has a file tree to open README.md from"
        )
    if not report.get("sessions"):
        return (
            "the workspace has no sessions, so there is no file tree to open "
            "README.md from"
        )
    if not report.get("tree_ready"):
        return (
            "the explorer showed no file tree within the 15 s wait — either none "
            "rendered or the fetch was still in flight; nothing to open README.md from"
        )
    return "README.md not in the explorer — editor never opened"


def _dock_state(page) -> dict:
    """The dock's own account of itself, for a Monaco timeout.

    Read from the live DOM because the classes are dockview's, not ours:
    `dv-active-group` marks the active group and `dv-active-tab` one tab inside
    each group (measured on the running app — every group has exactly one
    active tab, only one group is the active group).

    Never raises: this runs on the failure path, where a second exception would
    replace the finding with a traceback and lose the report.
    """
    try:
        return page.evaluate(
            """() => {
  const active = document.querySelector('.dv-active-group .dv-tab.dv-active-tab');
  const tabs = [...document.querySelectorAll('.dv-default-tab')]
    .map((t) => (t.textContent || '').trim());
  return {
    active_tab: active ? (active.textContent || '').trim() : null,
    editor_tab: tabs.indexOf('Editor') !== -1,
    groups: document.querySelectorAll('.dv-groupview').length,
    monaco_nodes: document.querySelectorAll('.monaco-editor').length,
  };
}"""
        )
    except Exception:  # the diagnosis must not outrank the finding
        return {}


def _monaco_timeout_reason(state: dict) -> str:
    """Why the editor never mounted, in the dock's own terms (pure: the tests drive it).

    #333 recorded "the editor never mounted" — five words that name no cause, so
    a recurrence costs a whole investigation to place. The dock state does name
    one: which tab is active, whether an Editor tab exists at all, how many
    groups there are, and whether any `.monaco-editor` node reached the document.
    A non-dict `state` (the evaluate failed) still produces a sentence rather
    than raising on the failure path.
    """
    if not isinstance(state, dict):
        state = {}
    active = state.get("active_tab") or "none"
    detail = [
        f'active tab "{active}"',
        f"{state.get('groups') or 0} dock group(s)",
        f"{state.get('monaco_nodes') or 0} .monaco-editor node(s)",
        "Editor tab present" if state.get("editor_tab") else "NO Editor tab",
    ]
    return "the editor never mounted (" + ", ".join(detail) + ")"


def _monaco_reflow(page, report: dict, shots: Path | None) -> None:
    """The editor must reflow with its container, not keep the width it had.

    The regression P1 could introduce is an editor that keeps the geometry it
    had before its container changed, so its width is sampled before, during and
    after a window resize: it must shrink with the window and come back with it.
    Three samples from the same locator, not a node-identity assertion — nothing
    here hides or moves the panel, so there is no unmount for it to survive, and
    `renderer: 'always'` is therefore not what this exercises. What the reflow
    does depend on is `automaticLayout` in `baseOptions()`; drop that and this
    goes red.

    What this does NOT cover, and no doc may claim it does: the
    hidden-then-revealed case. Hiding the editor needs either a panel-level
    `setVisible` — dockview's `DockviewPanelApi` omits it, only gridview panels
    have it — or a group action to click, and the group header renders
    `.dv-right-actions-container` with no children unless the app supplies
    actions (verified live: five containers, none populated). The palette
    (P3) now offers Hide commands, but this smoke does not drive it, so it
    asserts the reflow it can actually reach and records the gap instead of
    faking it.
    """
    if _activate_tab(page, "Editor"):
        page.wait_for_timeout(300)
    # #333: the walk leaves Explorer a background tab, and a dock panel that
    # was never active has not fetched its tree — the README opener then does
    # not exist and this probe recorded "the editor never mounted" on a healthy
    # app. Establish the precondition here rather than inheriting tab order.
    if _activate_tab(page, "Explorer") and not _wait_for_tree(page, timeout_ms=30_000):
        report["monaco"] = "the explorer tree never loaded"
        return
    # Root-level file in the session's workdir, so the explorer has a stable,
    # unambiguous target to open. A workdir with no README.md fails loudly here
    # rather than silently skipping the check.
    opener = page.locator('button[title="README.md"]')
    if opener.count() == 0:
        report["monaco"] = _no_readme_reason(report)
        return
    opener.first.click()
    # #372: the Explorer tab is the active group when the opener is clicked (the
    # step above made it so), so the file loads into the Editor group while that
    # group sits in the background. Activating the group that has to render the
    # editor is the precondition this wait depends on, so make it explicit
    # instead of inheriting whichever tab the walk left active. It is *not*
    # proven to be the cause of the recorded timeout — that flake did not
    # reproduce in 8 gate runs while this was written — which is why a timeout
    # now reports the dock state rather than repeating five words.
    if _activate_tab(page, "Editor"):
        page.wait_for_timeout(300)
    editor = page.locator(".monaco-editor")
    try:
        editor.first.wait_for(timeout=20_000)
    except Exception:  # the gate reports the miss, it does not raise
        report["monaco"] = _monaco_timeout_reason(_dock_state(page))
        return
    page.wait_for_timeout(800)
    before = editor.first.bounding_box()

    page.set_viewport_size({"width": 1100, "height": 760})
    page.wait_for_timeout(800)
    narrowed = editor.first.bounding_box()

    # Restore the viewport so the run leaves the page where it found it — and
    # so an editor that reflowed once and then stuck is caught as well.
    page.set_viewport_size({"width": 1500, "height": 950})
    page.wait_for_timeout(800)
    restored = editor.first.bounding_box()
    if shots:
        page.screenshot(path=str(shots / "dock-01-restored.png"))

    report["monaco"] = {
        "width_before": before["width"] if before else None,
        "width_narrowed": narrowed["width"] if narrowed else None,
        "width_restored": restored["width"] if restored else None,
    }


def _monaco_followed_its_container(m: object) -> bool:
    """Whether the editor tracked a container change in both directions.

    A resize does not remount the panel, so it cannot rely on a fresh mount to
    pick up new geometry: narrowing the window must narrow it, and restoring the
    window must restore it. Both halves matter — an editor that reflows once and
    then sticks passes the first and fails the second. A non-dict value means the
    check could not run at all, which is a failure too, not a pass.
    """
    if not isinstance(m, dict):
        return False
    before = m.get("width_before")
    narrowed = m.get("width_narrowed")
    restored = m.get("width_restored")
    if not before or not narrowed or not restored:
        return False
    if not narrowed < before:
        return False
    # Sub-pixel rounding, not slack: a stuck editor is out by hundreds.
    return abs(restored - before) <= 2


# ---- R88 #331: the closed-path View probe ------------------------------------
# Folded out of tools/view_layout_loop.py (a side script nothing ran, so a
# regression in it could not fail anything). The user's report was specific:
# clicking View on a wireframe card with the Artifacts panel CLOSED left a
# ~305px band inside the nav column and the dock wrapper auto-scrolled, leaving
# a strip at top and a black void below. Both defects are asserted here.
#
# The seeded layout is the user's, pasted verbatim from the #331 report:
# [nav 305][chat-group(chat,config,memory,graph,artifacts) 1110][trace 1110]
# [8-tab group 505] - no editor leaf, which is what selected the broken path.
VIEW_LAYOUT_SEED = {
    "v": 1,
    "preset": "default",
    "layout": {
        "grid": {
            "root": {
                "type": "branch",
                "data": [
                    {"type": "leaf", "data": {"views": ["nav"], "activeView": "nav", "id": "6"}, "size": 305},
                    {
                        "type": "branch",
                        "data": [
                            {
                                "type": "leaf",
                                "data": {
                                    "views": ["chat", "config", "memory", "graph", "artifacts"],
                                    "activeView": "artifacts",
                                    "id": "3",
                                },
                                "size": 659,
                            },
                            {"type": "leaf", "data": {"views": ["trace"], "activeView": "trace", "id": "1"}, "size": 194},
                        ],
                        "size": 1110,
                    },
                    {
                        "type": "leaf",
                        "data": {
                            "views": ["renders", "terminal", "processes", "explorer", "planning", "waterfall", "notes", "output"],
                            "activeView": "planning",
                            "id": "2",
                        },
                        "size": 505,
                    },
                ],
                "size": 853,
            },
            "width": 1920,
            "height": 853,
            "orientation": "HORIZONTAL",
        },
        "panels": {
            "nav": {"id": "nav", "contentComponent": "nav", "title": "Projects & sessions", "minimumWidth": 180},
            "chat": {"id": "chat", "contentComponent": "chat", "title": "Chat", "renderer": "always", "minimumWidth": 280},
            "config": {"id": "config", "contentComponent": "config", "title": "Config", "renderer": "always"},
            "memory": {"id": "memory", "contentComponent": "memory", "title": "Memory"},
            "graph": {"id": "graph", "contentComponent": "graph", "title": "Graph"},
            "artifacts": {"id": "artifacts", "contentComponent": "artifacts", "title": "Artifacts", "renderer": "always"},
            "trace": {"id": "trace", "contentComponent": "trace", "title": "Trace"},
            "renders": {"id": "renders", "contentComponent": "renders", "title": "Renders", "renderer": "always"},
            "terminal": {"id": "terminal", "contentComponent": "terminal", "title": "Terminal", "renderer": "always"},
            "processes": {"id": "processes", "contentComponent": "processes", "title": "Processes"},
            "explorer": {"id": "explorer", "contentComponent": "explorer", "title": "Explorer", "minimumWidth": 140},
            "planning": {"id": "planning", "contentComponent": "planning", "title": "Planning"},
            "waterfall": {"id": "waterfall", "contentComponent": "waterfall", "title": "Waterfall"},
            "notes": {"id": "notes", "contentComponent": "notes", "title": "Notes"},
            "output": {"id": "output", "contentComponent": "output", "title": "Output"},
        },
        "activeGroup": "3",
    },
}

_SEED_LAYOUT_JS = """(layout) => {
  localStorage.setItem('cd-layout-v1', JSON.stringify(layout));
}"""

_CLOSE_ARTIFACTS_JS = """() => {
  const tab = [...document.querySelectorAll('.dv-tab')].find(
    (t) => (t.textContent || '').indexOf('Artifacts') !== -1,
  );
  const close = tab && tab.querySelector('.dv-default-tab-action');
  if (!close) return false;
  close.click();
  return true;
}"""

_ACTIVATE_CHAT_JS = """() => {
  const tab = [...document.querySelectorAll('.dv-tab')].find(
    (t) => (t.textContent || '').trim() === 'Chat',
  );
  if (!tab) return false;
  tab.click();
  return true;
}"""

_CLICK_VIEW_JS = """() => {
  // The button lives in the chat panel's render overlay: Playwright's mouse
  // click reports "outside of the viewport" against dockview's parked overlay
  // geometry, so dispatch the DOM click the button actually listens for.
  const card = document.querySelector('button[data-view-artifact]');
  if (!card) return false;
  card.click();
  return true;
}"""

_MEASURE_LAYOUT_JS = """() => {
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
  };
  const groups = [...document.querySelectorAll('.dv-groupview')].map((g) => ({
    tabs: [...g.querySelectorAll('.dv-tab')].map((t) => (t.textContent || '').trim()),
    box: box(g),
  }));
  // The wrapper is the element our JSX puts around DockviewReact, tagged
  // `data-dock-wrapper`: a class-name guess matched dockview's own scroll
  // container instead (overflow: visible) and failed the belt on a healthy app.
  const wrapper = document.querySelector('[data-dock-wrapper]');
  const saved = JSON.parse(localStorage.getItem('cd-layout-v1') || 'null');
  const leaves = [];
  const walk = (n) => {
    if (!n) return;
    if (n.type === 'leaf') leaves.push(n.data.views);
    if (n.type === 'branch') (n.data || []).forEach(walk);
  };
  if (saved && saved.layout) walk(saved.layout.grid.root);
  const artifacts = groups.find((g) => g.tabs.indexOf('Artifacts') !== -1);
  return {
    wrapper_overflow: wrapper ? getComputedStyle(wrapper).overflow : null,
    wrapper_scroll_top: wrapper ? wrapper.scrollTop : null,
    artifacts_box: artifacts ? artifacts.box : null,
    groups,
    doc: [document.documentElement.scrollWidth, document.documentElement.scrollHeight],
    viewport: [window.innerWidth, window.innerHeight],
    saved_leaves: leaves,
  };
}"""


def _view_layout_failures(m: dict) -> list[str]:
    """Every #331 assertion over one measurement set (pure: the tests drive it).

    One entry per shipped defect, so a failure names the bug rather than a
    generic "layout wrong": the sidebar band, the belt, the void, the document
    scroll and the persisted layout all fail separately.

    The numeric guards derive from `VIEW_LAYOUT_SEED`'s geometry — nav column
    305, the chat/trace column pair 1110 wide, grid height 853 — so a seed with
    a different shape needs these re-derived, not reused.
    """
    fails: list[str] = []
    # The belt: overflow-hidden was still programmatically scrollable, so the
    # dock wrapper's focus auto-scroll slid the whole grid up.
    if m.get("wrapper_overflow") != "clip":
        fails.append(f"belt: wrapper overflow={m.get('wrapper_overflow')}, expected clip")
    if m.get("wrapper_scroll_top") not in (0, None):
        fails.append(f"belt: wrapper scrolled (scrollTop={m.get('wrapper_scroll_top')})")
    # Placement: the center column, not a band inside the nav sidebar.
    art = m.get("artifacts_box")
    if not art:
        fails.append("placement: no Artifacts group after View")
    elif art["x"] < 300 or art["w"] < 900:
        fails.append(f"placement: Artifacts landed as a sidebar band {art}")
    groups = m.get("groups") or []
    if any((g.get("box") or {}).get("y", 0) < 0 for g in groups):
        fails.append("void: a group scrolled off-screen top")
    bottoms = [b for b in ((g.get("box") or {}).get("y", 0) + (g.get("box") or {}).get("h", 0) for g in groups) if b]
    if bottoms and max(bottoms) < 850:
        fails.append(f"void: grid ends at y={max(bottoms)} (<850) - black void below")
    if m.get("doc") != m.get("viewport"):
        fails.append(f"document scroll {m.get('doc')} != viewport {m.get('viewport')}")
    # The debounced save must not persist an artifacts-only sidebar leaf.
    if any(v == ["artifacts"] for v in m.get("saved_leaves") or []):
        fails.append("save: artifacts-only sidebar leaf persisted")
    return fails


def _await_tab(page, label: str, present: bool, timeout_ms: int = 15_000) -> bool:
    """Wait until the dock does (or no longer does) show a tab labelled `label`.

    A deterministic condition, not a sleep: the R231 lesson was that a fixed
    wait photographs whichever state the machine happened to reach.
    """
    expression = (
        "([label, want]) => [...document.querySelectorAll('.dv-tab')]"
        ".some((t) => (t.textContent || '').includes(label)) === want"
    )
    try:
        page.wait_for_function(expression, arg=[label, present], timeout=timeout_ms)
        return True
    except Exception:
        # The caller records a named reason: a timeout here is a diagnosis, and
        # swallowing it silently is what turned #231 into a false green.
        return False


def _await_view_card(page, timeout_ms: int) -> bool:
    """Whether the chat panel rendered a View deep-link (an `emitted` card).

    The card is fed by the artifacts fetch, so its *presence* is the condition
    — waiting on the dock tab instead raced the fetch and reported "no View
    button" on a healthy session.
    """
    try:
        page.wait_for_function(
            "(sel) => document.querySelector(sel) !== null",
            arg="button[data-view-artifact]",
            timeout=timeout_ms,
        )
        return True
    except Exception:
        # Diagnosed by the caller: absence before the run means the step cannot
        # run, absence after the reload names a failure.
        return False


def _view_layout(page, report: dict, shots: Path | None) -> None:
    """R88 #331: View on a wireframe card with Artifacts closed, no editor leaf.

    Absent `view_layout` means the step could not run (no emitted artifact card
    in this session) and `verdict()` exempts it; present-without-`ok` is a
    defect, like R65's resize probe.
    """
    if not _await_view_card(page, timeout_ms=8_000):
        return
    probe: dict = {"ok": False}
    report["view_layout"] = probe
    page.set_viewport_size({"width": 1920, "height": 949})
    page.evaluate(_SEED_LAYOUT_JS, VIEW_LAYOUT_SEED)
    # A real navigation, not `location.reload()` inside the evaluate: the
    # in-page call destroys the execution context mid-wait, which the tab
    # predicate below would read as a timeout on a healthy reload.
    page.reload(wait_until="domcontentloaded")
    if not _await_tab(page, "Artifacts", present=True):
        probe["reason"] = "seeded user layout did not restore the Artifacts tab"
        return
    if not _await_view_card(page, timeout_ms=20_000):
        probe["reason"] = "no View button in the chat panel after the layout seed"
        return
    if not page.evaluate(_CLOSE_ARTIFACTS_JS):
        probe["reason"] = "Artifacts tab has no close affordance"
        return
    if not _await_tab(page, "Artifacts", present=False):
        probe["reason"] = "Artifacts tab did not close"
        return
    if not page.evaluate(_ACTIVATE_CHAT_JS):
        probe["reason"] = "no Chat tab to activate before clicking View"
        return
    if not page.evaluate(_CLICK_VIEW_JS):
        probe["reason"] = "no View button in the chat panel"
        return
    if not _await_tab(page, "Artifacts", present=True):
        probe["reason"] = "Artifacts did not reopen after View"
        return
    measure = page.evaluate(_MEASURE_LAYOUT_JS)
    probe.update(measure)
    if shots:
        page.screenshot(path=str(shots / "view-layout.png"))
    fails = _view_layout_failures(measure)
    if fails:
        probe["reason"] = "; ".join(fails)
        return
    probe["ok"] = True


def verdict(report: dict) -> int:
    """1 when the run reveals a defect, else 0.

    Extracted from `run()` so the decision can be exercised without a browser:
    a gate whose failure paths are never executed is a gate nobody knows works.
    Every key is read with a default, so a partial report — a boot crash, or a
    hand-built one in the tests — reaches a verdict instead of raising KeyError.
    A missing tab count counts as a defect: the walk never completed.
    """
    console_errors = report.get("console_errors") or []
    unexpected = [
        e
        for e in console_errors
        if not any(b in e for b in BENIGN_CONSOLE) and NETWORK_NOISE not in e
    ]
    report["console_errors_unexpected"] = unexpected
    # The designed ones are filtered here too: the boot's auth-cookie probe logs
    # a 401 "Failed to load resource", and grading that as a network failure made
    # the walk red on the app working as intended (#380). It stays in the raw
    # `console_errors` list above, which is reported but not fatal — the
    # distinction this file's docstring promises, which only held for the
    # *unexpected* list before.
    report["console_errors_network"] = [
        e
        for e in console_errors
        if NETWORK_NOISE in e and not any(b in e for b in BENIGN_CONSOLE)
    ]
    has_session = bool(report.get("sessions"))

    def tab_failed(v: object) -> bool:
        if not isinstance(v, dict):
            return True  # "MISSING" and anything else unexpected
        return bool(
            v.get("crashed")
            or v.get("poll_error")
            or (has_session and v.get("placeholder"))
            # R59: the gate reports whether the panel body was really on
            # screen; a report entry without the key (hand-built) is exempt.
            or v.get("visible") is False
        )

    # The expected entry count comes from the walk: the whole catalogue in the
    # dock shell. Defaulting to the gate's own table keeps a hand-built report
    # meaningful.
    expected_entries = report.get("expected_entries", len(DOCK_PANELS))
    monaco = report.get("monaco")
    monaco_failed = monaco is not None and not _monaco_followed_its_container(monaco)
    # R64: the sidebar panel list's click probe. Present-but-not-opened is a
    # defect; absent is exempt - reports the walk cannot reach (boot crash,
    # hand-built) fail through their own keys, like `visible`.
    sidebar = report.get("sidebar_panel_open")
    sidebar_failed = isinstance(sidebar, dict) and sidebar.get("opened") is not True
    # R65: the off-centre sash drag. Same exemption pattern as the sidebar
    # probe: absent means the step could not run, which fails through its own
    # reason key when it ran and did not pass.
    resize = report.get("chat_resize")
    resize_failed = isinstance(resize, dict) and resize.get("resized") is not True
    # R88 #331: the closed-path View placement/belt probe. Same exemption
    # pattern: absent means the step could not run (no artifact card emitted in
    # this session); present-without-ok is a defect.
    view_layout = report.get("view_layout")
    view_layout_failed = isinstance(view_layout, dict) and view_layout.get("ok") is not True
    failed = (
        report.get("crashed") is not None
        or report.get("page_errors")
        or unexpected
        or report.get("api_5xx")
        or report.get("panel_drift") is not None
        or report.get("sessions_error") is not None
        or report.get("tab_count", 0) != expected_entries
        or monaco_failed
        or sidebar_failed
        or resize_failed
        or view_layout_failed
        or any(tab_failed(v) for v in (report.get("tabs") or {}).values())
    )
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8765", help="running app URL")
    parser.add_argument("--shots", default="", help="directory for screenshots (omit to skip)")
    parser.add_argument(
        "--workdir", default=str(REPO), help="workspace to query sessions for (default: this repo)"
    )
    args = parser.parse_args()

    report, code = run(
        args.base,
        Path(args.shots) if args.shots else None,
        str(Path(args.workdir).resolve()),
    )
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
