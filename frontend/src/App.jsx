// CodingDude — a personal coding agent.
// Copyright (C) 2025 Cyberflex (https://www.cyberflex.io)
//
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU Affero General Public License as published
// by the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
// GNU Affero General Public License for more details.
//
// You should have received a copy of the GNU Affero General Public License
// along with this program.  If not, see <https://www.gnu.org/licenses/>.
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { api, authLocal, call, checkAuth } from './api'
import { mergeProcesses } from './processes'
import { resolveModelSend } from './modelpick'
import { pendingArtifacts, emittedArtifacts } from './artifacts'

// Chrome (fixed surfaces) and panels (dockable in P1). App keeps only the
// session/SSE state machine and the layout; every visible surface lives in
// its own module.
import { Login } from './chrome/Login.jsx'
import { useFileWorkspace } from './store/useFileWorkspace.js'
import { useSessionRuns } from './store/useSessionRuns.js'
// R59 P4: the dockable shell is the only shell. Still lazy so the login page
// and the SSE state machine load before dockview (~98 KB gzip) does — the
// split is about startup order now, not about a second layout existing.
const Workspace = lazy(() =>
  import('./workspace/Workspace.jsx').then((m) => ({ default: m.Workspace })),
)

// R35 #72: bottom dock — VS Code panel position. Processes comes in as a
// prop (App polls it); it used to be a bare-identifier crash in this scope.
// R59 P4: the classic sixteen-tab DockPanel lived here. Every panel it
// hosted now ships in the dock shell (src/workspace/); its error seam
// survives as the per-panel [data-poll-error] banner and the store's
// per-topic errors.

export default function App() {
  const [loggedIn, setLoggedIn] = useState(null) // null = checking cookie
  const [workdir, setWorkdir] = useState(localStorage.getItem('codingdude-workdir') || '')
  const [sessions, setSessions] = useState([])
  const [projects, setProjects] = useState([])
  const [activeProject, setActiveProject] = useState(null)
  const [activeSession, setActiveSession] = useState(null)
  const [processes, setProcesses] = useState([]) // R31 #63: every spawned process, tracked until exit
  const [error, setError] = useState('')
  // #189: pending choice/spec artifacts surface in the chat, not just the dock.
  const [artifactsAll, setArtifactsAll] = useState([])
  const [focusDiffTab, setFocusDiffTab] = useState(0)
  const [srv, setSrv] = useState(null)
  const [theme, setTheme] = useState(() =>
    localStorage.getItem('cd-theme') === 'light' ? 'light' : 'dark'
  )
  const [models, setModels] = useState(null)
  // #307: a failed /models fetch is surfaced through the picker (disabled +
  // readable message) instead of the select silently vanishing.
  const [modelsError, setModelsError] = useState('')
  const [model, setModel] = useState(() => localStorage.getItem('cd-model') || '')
  const [yolo, setYolo] = useState(() => localStorage.getItem('cd-yolo') === '1')
  // R100: per-conversation OTel recording. Tri-state on purpose — `null` means
  // this browser has never made a choice, so the config default decides. It is
  // deliberately NOT seeded into state: seeding turned the config default into
  // something the persistence effect below read as a choice, stamped it into
  // localStorage, and from then on a later `[telemetry] enabled` change could
  // never take effect in this browser. `traceSwitchState` already resolves
  // `null` against `/telemetry/status` for display, so nothing needs seeding.
  const [otel, setOtel] = useState(() => {
    const stored = localStorage.getItem('cd-otel')
    return stored === null ? null : stored === '1'
  })
  const [telemetry, setTelemetry] = useState(null)
  // #300 DE-6: long-run work-mode level ('' = off). Deliberately NOT persisted
  // — the feature contract is per-run opt-in, never a sticky default.
  const [longRun, setLongRun] = useState('')
  const [suggestMode, setSuggestMode] = useState(() => localStorage.getItem('cd-suggest') === '1')
  const [fixLoop, setFixLoop] = useState(false)
  // R35 #72: shared file workspace — tree lives in the explorer panel, editor
  // in the editor panel; the dock shell owns all geometry (P4 removed the
  // classic resizable panes and panes.ts with it).
  const fileWs = useFileWorkspace(activeSession)


  // Any 401 tries a silent re-login first; only a failed grant shows the form.
  useEffect(() => {
    const onUnauthorized = async () => {
      if (!(await authLocal())) setLoggedIn(false)
    }
    window.addEventListener('cd-unauthorized', onUnauthorized)
    return () => window.removeEventListener('cd-unauthorized', onUnauthorized)
  }, [])

  // Backend build marker (version + boot time): fetched once logged in.
  useEffect(() => {
    if (!loggedIn) return
    call('/health').then(setSrv).catch(() => {})
  }, [loggedIn])

  // Theme: persist + apply to <html data-theme> so the token layer switches.
  useEffect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('cd-theme', theme)
  }, [theme])

  // Model + YOLO: fetch the lineup once, persist the choice per browser.
  useEffect(() => {
    if (!loggedIn) return
    // #307: no silent catch — the picker must explain itself when the
    // lineup is unavailable.
    const load = () => api.listModels()
      .then((m) => { setModels(m); setModelsError('') })
      .catch((e) => setModelsError(String(e.message || e)))
    load()
    // A menu entry sends the model name it was loaded with, so a change in
    // Settings must reload the menu or the next message goes to the old model.
    window.addEventListener('cd-settings-changed', load)
    return () => window.removeEventListener('cd-settings-changed', load)
  }, [loggedIn])
  useEffect(() => { localStorage.setItem('cd-model', model) }, [model])
  useEffect(() => { localStorage.setItem('cd-yolo', yolo ? '1' : '0') }, [yolo])
  // R100: persist only a real choice — never stamp the config default into
  // this browser, or a later config change could never take effect here.
  useEffect(() => {
    if (otel !== null) localStorage.setItem('cd-otel', otel ? '1' : '0')
  }, [otel])

  // R100: the trace dot must show the collector leg too. Polled, because a
  // viewer started after this page loaded has to turn the dot green.
  useEffect(() => {
    if (!loggedIn) return undefined
    let alive = true
    const load = () => call('/telemetry/status')
      .then((s) => { if (alive) setTelemetry(s) })
      .catch(() => { if (alive) setTelemetry(null) })
    load()
    const timer = setInterval(load, 20000)
    return () => { alive = false; clearInterval(timer) }
  }, [loggedIn])

  // Notifications: tab title + sound + toast on run state changes.
  const [notify, setNotify] = useState(() => localStorage.getItem('cd-notify') === '1')

  function toggleNotify() {
    const next = !notify
    setNotify(next)
    localStorage.setItem('cd-notify', next ? '1' : '0')
    if (next && 'Notification' in window && Notification.permission === 'default') {
      Notification.requestPermission()
    }
  }
  // Called once per change of a session's status, also for a session in the
  // background (#504), so the note says which one it is.
  function onStatus(sid, status) {
    const note = status === 'finished' ? '✓ CodingDude — done'
      : status === 'stopped' ? '■ CodingDude — stopped'
        : status.startsWith('waiting') ? '⏸ CodingDude — needs you'
          : status.startsWith('error') ? '✗ CodingDude — error' : ''
    if (!note) return
    if (notify && 'Notification' in window && Notification.permission === 'granted') {
      const title = sessions.find((s) => s.session_id === sid)?.title
      try { new Notification(note, title ? { body: title } : undefined) } catch { /* unavailable */ }
    }
    const audio = new Audio('data:audio/wav;base64,UklGRl9vT19XQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQAAAAA=')
    audio.volume = 0.3
    audio.play().catch(() => {})
  }
  // #504: every session has its own run, messages and status; this screen
  // shows the selected one while the others go on.
  const workdirRef = useRef(workdir)
  workdirRef.current = workdir
  const { run, quietSeconds, states, ...sessionRuns } = useSessionRuns({
    loggedIn,
    activeSession,
    onStatus,
    onRunsChanged: () => refreshSessions(workdirRef.current),
  })
  const { messages, streaming, status } = run
  const anyWaiting = [...states.values()].includes('waiting')
  useEffect(() => {
    document.title = anyWaiting ? '⏸ CodingDude — needs you'
      : states.size ? '▶ CodingDude'
        : status === 'finished' ? '✓ CodingDude — done'
          : status === 'stopped' ? '■ CodingDude — stopped'
            : status.startsWith('error') ? '✗ CodingDude — error' : 'CodingDude'
  }, [anyWaiting, states.size, status])

  // Transparent auth: valid cookie skips login; otherwise the local browser
  // gets one silently. The password form is only a fallback for old browsers.
  useEffect(() => {
    const boot = async () => {
      let ok = await checkAuth()
      if (!ok) ok = await authLocal()
      setLoggedIn(ok)
      // Session loading happens in ONE place: the projects effect below,
      // which reconciles the selected project and its sessions together.
    }
    boot()
  }, [])

  const refreshSessions = useCallback(async (wd) => {
    if (!wd) return
    try {
      const list = await api.listSessions(wd)
      setSessions(list)
      setError('')
      // Invariant (RC-4 fix): a selected session must belong to the selected
      // folder. Anything else auto-resumes this project's most recent session.
      setActiveSession((cur) => {
        if (cur && list.some((s) => s.session_id === cur)) return cur
        return list[0]?.session_id || null
      })
    } catch (e) {
      setError(String(e.message))
    }
  }, [])

  useEffect(() => {
    if (loggedIn) {
      api.listProjects().then((list) => {
        setProjects(list)
        // Restore the saved project by id, else the most recently active one
        // (the backend returns projects recent-first).
        const saved = localStorage.getItem('cd-project-id')
        const match = list.find((x) => x.id === Number(saved)) || list[0]
        if (match) {
          setActiveProject(match)
          setWorkdir(match.workdir)
          refreshSessions(match.workdir)
        }
      }).catch(() => {})
    }
  }, [loggedIn, refreshSessions])

  // Persist the selection so the next startup resumes exactly where you
  // stopped — previously codingdude-workdir was only saved on newSession(),
  // and cd-project-id was read but never written.
  useEffect(() => {
    if (activeProject) localStorage.setItem('cd-project-id', String(activeProject.id))
  }, [activeProject])
  useEffect(() => {
    if (workdir) localStorage.setItem('codingdude-workdir', workdir)
  }, [workdir])

  function newSession() {
    if (!workdir) return
    api
      .createSession(workdir)
      .then((r) => {
        setActiveSession(r.session_id)
        refreshSessions(workdir)
      })
      .catch((e) => setError(String(e.message)))
  }

  function send(prompt, image) {
    if (!activeSession) return
    // Invariant guard (RC-4): never send into a session that isn't in the
    // selected project's session list (wrong-folder execution).
    if (!sessions.some((s) => s.session_id === activeSession)) {
      setError('active session does not belong to the selected project — pick or create a session here')
      return
    }
    setError('')
    sessionRuns.send(activeSession, prompt, image, (messageId) => api.startRun(
      activeSession,
      prompt,
      resolveModelSend(models, model).send,
      fixLoop,
      image ? image.b64 : null,
      yolo,
      longRun || null,
      // R100: per-run recording switch; null = let [telemetry] decide.
      otel,
      messageId,
    ))
  }

  // R31 #63: track every process the session spawned (server DB is the
  // source of truth) until it exits — visible even when a run wedges.
  useEffect(() => {
    if (!activeSession) {
      setProcesses([])
      return
    }
    let alive = true
    const load = () =>
      call(`/sessions/${activeSession}/processes`)
        .then((rows) => {
          if (alive) setProcesses((prev) => mergeProcesses(prev, rows || []))
        })
        .catch(() => {}) // transient; next poll retries
    load()
    const t = setInterval(load, 3000)
    return () => {
      alive = false
      clearInterval(t)
    }
  }, [activeSession])

  // #189: poll artifacts for the active session so pending cards surface in
  // the chat (the run SSE has no artifact event; the Artifacts tab alone hid them).
  useEffect(() => {
    if (!activeSession) {
      setArtifactsAll([])
      return
    }
    let alive = true
    const load = () =>
      call(`/sessions/${activeSession}/artifacts`)
        .then((rows) => { if (alive) setArtifactsAll(rows || []) })
        .catch(() => {}) // transient; next poll retries
    load()
    const t = setInterval(load, 3000)
    return () => {
      alive = false
      clearInterval(t)
    }
  }, [activeSession])
  const pending = pendingArtifacts(artifactsAll)
  // R87 #326: emitted artifacts (wireframes, html) surface in chat with a
  // View deep-link — the Artifacts dock panel alone hid them (#189 class).
  const emitted = emittedArtifacts(artifactsAll)

  // R59 P1: prop bags for the dock shell (historically shared with the
  // classic layout so the two could be compared). The dock is the only shell.
  const agentStripProps = {
    status: streaming ? status : 'idle',
    quietSeconds,
    hasChanges: run.hasChanges,
    streaming,
    onReviewChanges: () => setFocusDiffTab((n) => n + 1),
  }
  const sidebarProps = {
    projects,
    activeProject,
    workdir,
    setWorkdir,
    sessions,
    activeSession,
    sessionStates: states,
    onSelect: (id) => {
      setActiveSession(id) // history loads via the activeSession effect
    },
    onNewSession: newSession,
    onSelectProject: (p) => {
      setActiveProject(p)
      setWorkdir(p.workdir)
      setActiveSession(null)
      refreshSessions(p.workdir)
    },
    onAddProject: (name, wd) => {
      api.addProject(name, wd)
        .then((proj) => {
          setProjects((list) => [...list, proj].sort((a, b) => a.name.localeCompare(b.name)))
          setActiveProject(proj)
          setWorkdir(proj.workdir)
          setActiveSession(null)
        })
        .catch((e) => setError(String(e.message)))
    },
    onDeleteProject: (id) => {
      api.deleteProject(id).catch(() => {})
      setProjects((list) => list.filter((x) => x.id !== id))
      if (activeProject?.id === id) setActiveProject(null)
    },
  }
  const promptProps = {
    sessionId: activeSession,
    onSend: send,
    disabled: !activeSession,
    running: streaming,
    returned: run.returned,
    onReturnedTaken: () => sessionRuns.takeReturned(activeSession),
    suggestMode,
    setSuggestMode: (v) => { setSuggestMode(v); localStorage.setItem('cd-suggest', v ? '1' : '0') },
    fixLoop,
    setFixLoop,
    models,
    modelsError,
    model,
    setModel,
    yolo,
    setYolo,
    otel,
    setOtel,
    telemetry,
    longRun,
    setLongRun,
    notify,
    toggleNotify,
  }
  const chatProps = {
    messages,
    queued: run.queued,
    waiting: streaming && status.startsWith('waiting'),
    streaming,
    onStop: () => sessionRuns.stop(activeSession),
    onDecide: (decision) => sessionRuns.decide(activeSession, decision),
    suggestMode,
    onEditRevert: (index, edit) => sessionRuns.revertEdit(activeSession, index, edit),
    runId: run.runId,
    changedNothing: run.changedNothing,
    takeovers: run.takeovers,
    loadProblems: run.loadProblems,
    copy: sessions.find((s) => s.session_id === activeSession)?.copy || null,
  }
  const footerProps = {
    activeSession,
    sessions,
    workdir,
    srv,
    theme,
    onToggleTheme: () => setTheme((t) => (t === 'dark' ? 'light' : 'dark')),
    processes,
  }

  if (loggedIn === null) {
    return <div className="flex h-screen items-center justify-center bg-neutral-900 text-neutral-500">connecting…</div>
  }

  if (!loggedIn) {
    return (
      <Login
        onLoggedIn={() => {
          setLoggedIn(true)
          setError('')
          refreshSessions(workdir)
        }}
      />
    )
  }

  // R59 P4: the dockable shell is the only shell. The Suspense stub shows
  // while the workspace chunk loads (login-first startup order).
  return (
    <Suspense
      fallback={
        <div className="flex h-screen items-center justify-center bg-neutral-900 text-neutral-500">
          loading workspace…
        </div>
      }
    >
      <Workspace
        error={error || run.error}
        agentStrip={agentStripProps}
        sidebar={sidebarProps}
        fileWs={fileWs}
        onAsk={send}
        sessionId={activeSession}
        prompt={promptProps}
        pending={pending}
        emitted={emitted}
        chat={chatProps}
        footer={footerProps}
        reviewDiff={focusDiffTab}
        workdir={workdir}
        onRefreshArtifacts={() => {
          call(`/sessions/${activeSession}/artifacts`).then(setArtifactsAll).catch(() => {})
        }}
      />
    </Suspense>
  )
}

