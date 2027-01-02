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
// #504: the live connections behind sessionRuns.ts, one per working session.
// Switching sessions leaves them open, so a run keeps being recorded while the
// user looks at another one.
import { useCallback, useEffect, useReducer, useRef, useState } from 'react'
import { api, call } from '../api'
import { parseRevealArgs } from '../citations'
import { SSE_MAX_RETRIES, runToReattach, sseRetryDelayMs } from '../reattach'
import {
  IDLE_RUN, applyEvent, dropRestored, endRun, giveBack, isTerminal, queueMessage, resumeRun, sessionStates, startRun, turnsFrom,
} from '../sessionRuns'

const LIVE_POLL_MS = 5000
// #505: a run ended with unread messages and the server starts the next one
// with them. Look for it often, and after this many looks give the text back.
const NEXT_RUN_POLL_MS = 1000
const NEXT_RUN_POLLS = 10

const newId = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`

/** `onStatus(sessionId, status)` fires once per change, also for sessions in
 * the background; `onRunsChanged()` when a run started or ended somewhere. */
export function useSessionRuns({ loggedIn, activeSession, onStatus, onRunsChanged }) {
  const runs = useRef(new Map()) // session_id -> SessionRun
  const streams = useRef(new Map()) // session_id -> { runId, es, timer, seq, lastEvent }
  const ended = useRef(new Set()) // run ids this screen saw the end of
  const askSeq = useRef(0)
  const stopping = useRef(new Map()) // session_id -> the Stop request on its way
  const pollNow = useRef(() => {})
  const [, redraw] = useReducer((n) => n + 1, 0)
  const [live, setLive] = useState(() => new Map()) // session_id -> { run_id, waiting }
  const latest = useRef({})
  latest.current = { activeSession, onStatus, onRunsChanged }

  const get = (sid) => runs.current.get(sid) || IDLE_RUN

  const update = useCallback((sid, change) => {
    const before = get(sid)
    const after = change(before)
    if (after === before) return
    runs.current.set(sid, after)
    const moved = after.status !== before.status
    // A background session's text needs no redraw, only its place in the list.
    if (sid === latest.current.activeSession || moved || after.streaming !== before.streaming) redraw()
    if (moved) latest.current.onStatus(sid, after.status)
  }, [])

  const close = useCallback((sid) => {
    const s = streams.current.get(sid)
    if (!s) return
    s.es?.close()
    clearTimeout(s.timer)
    if (s.runId) ended.current.add(s.runId)
    streams.current.delete(sid)
  }, [])

  const loadMessages = useCallback(async (sid) => {
    const raw = await api.getMessages(sid).catch(() => null) // the next visit retries
    // A run that started meanwhile owns the chat now.
    if (!raw || streams.current.has(sid)) return
    update(sid, (run) => ({ ...run, messages: turnsFrom(raw) }))
  }, [update])

  const settle = useCallback((sid, change) => {
    close(sid)
    update(sid, change)
    loadMessages(sid)
    latest.current.onRunsChanged()
    if (get(sid).queued.length) pollNow.current()
  }, [close, update, loadMessages])

  const connect = useCallback((sid, s, attempt = 0) => {
    // (R2) An SSE error is not the end of a run: reattach with backoff, and
    // conclude it ended only when the server says the worker is gone.
    const es = new EventSource(api.eventStreamUrl(s.runId))
    s.es = es
    es.onmessage = (e) => {
      if (streams.current.get(sid) !== s) return
      s.lastEvent = Date.now()
      attempt = 0
      // The server replays from the first event on every connection.
      const seq = Number(e.lastEventId) || 0
      if (seq && seq <= s.seq) return
      if (seq === 1) update(sid, dropRestored)
      s.seq = seq || s.seq
      let ev
      try {
        ev = JSON.parse(e.data)
      } catch {
        console.warn('skipping malformed SSE data', e.data)
        return
      }
      // R69 #261: reveal_code is pure UI signalling, for the session on screen.
      if (ev.type === 'TOOL_CALL_START' && ev.tool_name === 'reveal_code'
        && sid === latest.current.activeSession) {
        const target = parseRevealArgs(ev.args)
        if (target) window.dispatchEvent(new CustomEvent('cd-open-file', { detail: target }))
      }
      const askId = ev.type === 'ASK_USER' ? ++askSeq.current : 0
      const change = (run) => applyEvent(run, ev, askId)
      if (isTerminal(ev)) settle(sid, change)
      else update(sid, change)
    }
    es.onerror = () => {
      es.close()
      if (streams.current.get(sid) !== s) return
      if (attempt >= SSE_MAX_RETRIES) {
        // #78: the run may still have finished and stored its answer.
        settle(sid, (run) => endRun(run, 'error',
          'lost connection to the run — reload the session to see its persisted output'))
        return
      }
      update(sid, (run) => ({ ...run, status: 'connection lost — reconnecting…' }))
      s.timer = setTimeout(async () => {
        const answer = await call(`/runs/${s.runId}/alive`).catch(() => null)
        if (streams.current.get(sid) !== s) return
        if (answer && !answer.alive) {
          settle(sid, (run) => endRun(run, 'finished'))
          return
        }
        if (answer) update(sid, (run) => ({ ...run, status: 'running' }))
        connect(sid, s, attempt + 1)
      }, sseRetryDelayMs(attempt))
    }
  }, [settle, update])

  /** Claim the session's one stream slot before anything is awaited. */
  const open = useCallback((sid, runId) => {
    const s = { runId, es: null, timer: 0, seq: 0, lastEvent: Date.now() }
    streams.current.set(sid, s)
    return s
  }, [])

  /** Follow a run this screen did not start: the stored chat first, then the
   * run's replayed events. */
  const resume = useCallback((sid, runId) => {
    close(sid)
    const s = open(sid, runId)
    Promise.all([api.getMessages(sid), call(`/runs/${runId}/alive`)]).then(([raw, { alive, prompt }]) => {
      if (streams.current.get(sid) !== s) return
      if (!alive) {
        settle(sid, (run) => (run.streaming ? endRun(run, 'finished') : run))
        return
      }
      update(sid, (run) => resumeRun(run, turnsFrom(raw), prompt || '', runId))
      connect(sid, s)
    }).catch(() => { // not followed after all: the next poll tries again
      if (streams.current.get(sid) !== s) return
      streams.current.delete(sid)
      update(sid, (run) => (run.streaming ? endRun(run, 'connection lost') : run))
    })
  }, [close, open, connect, settle, update])

  /** #505: a message to a session that is working. */
  function sendMore(sid, prompt, image, start) {
    const id = newId()
    update(sid, (run) => queueMessage(run, { id, text: prompt, image, nextRun: Boolean(image) }))
    start(id).then(({ run_id, queued }) => {
      // Not queued: the run was over by then, and this is the next one.
      if (queued || streams.current.get(sid)?.runId === run_id) return
      if (get(sid).queued.some((q) => q.id === id)) {
        resume(sid, run_id)
        return
      }
      ended.current.add(run_id) // Stop already gave the text back
      api.cancelRun(run_id).catch(() => {})
    }).catch((e) => update(sid, (run) => ({ ...giveBack(run, id), error: String(e.message) })))
  }

  /** `start(messageId)` asks the server to run the prompt. */
  function send(sid, prompt, image, start) {
    if (!sid) return
    if (get(sid).streaming) {
      sendMore(sid, prompt, image, start)
      return
    }
    close(sid)
    const s = open(sid, null)
    update(sid, (run) => startRun(run, prompt))
    // A Stop still on its way must not meet this message.
    Promise.resolve(stopping.current.get(sid)).then(() => start(newId())).then(({ run_id, queued }) => {
      if (queued) { // working after all, started in another tab
        if (streams.current.get(sid) === s) resume(sid, run_id)
        return
      }
      s.runId = run_id
      if (streams.current.get(sid) !== s) { // Stop came before the run had an id
        ended.current.add(run_id)
        api.cancelRun(run_id).catch(() => {})
        return
      }
      update(sid, (run) => ({ ...run, runId: run_id }))
      connect(sid, s)
      latest.current.onRunsChanged()
    }).catch((e) => {
      if (streams.current.get(sid) !== s) return
      close(sid)
      update(sid, (run) => endRun(run, 'error', String(e.message)))
    })
  }

  function stop(sid) {
    const { runId } = get(sid)
    if (runId) {
      const sent = api.cancelRun(runId).catch(() => {}).then(() => {
        if (stopping.current.get(sid) === sent) stopping.current.delete(sid)
      })
      stopping.current.set(sid, sent)
    }
    close(sid)
    // #145: no card may outlive its run.
    update(sid, (run) => giveBack({ ...endRun(run, 'stopped'), runId: null }))
  }

  function decide(sid, decision) {
    const { runId } = get(sid)
    update(sid, (run) => applyEvent(run, { type: 'GATE_RESOLVED' }))
    if (runId) {
      api.approve(runId, decision).catch((e) => update(sid, (run) => ({ ...run, error: String(e.message) })))
    }
  }

  function revertEdit(sid, index, edit) {
    update(sid, (run) => ({
      ...run,
      messages: run.messages.map((m, i) => (
        i === index && m.edits ? { ...m, edits: m.edits.filter((x) => x !== edit) } : m)),
    }))
  }

  /** No next run came. A short one may have come and gone between two looks:
   * then its message is in the stored chat. */
  const giveBackUnread = useCallback(async (sid) => {
    const raw = await api.getMessages(sid).catch(() => null)
    if (!raw || streams.current.has(sid)) return
    const messages = turnsFrom(raw)
    const words = messages.filter((m) => m.role === 'user').map((m) => m.text)
    update(sid, (run) => giveBack({
      ...run, messages, queued: run.queued.filter((q) => !words.some((w) => w.endsWith(q.text))),
    }))
  }, [update])

  const takeReturned = useCallback((sid) => {
    update(sid, (run) => (run.returned ? { ...run, returned: null } : run))
  }, [update])

  // Which sessions work, also those started elsewhere.
  useEffect(() => {
    if (!loggedIn) return undefined
    let timer
    let gone = false
    let known = ''
    let turn = 0
    const looks = new Map() // session_id -> polls without the run it waits for
    const unread = () => [...runs.current].filter(
      ([sid, r]) => r.queued.length && !r.streaming && !streams.current.has(sid)).map(([sid]) => sid)
    const poll = async () => {
      clearTimeout(timer)
      const mine = ++turn
      const active = await api.activeRuns().catch(() => null)
      if (gone || mine !== turn) return
      if (active) {
        const now = active.filter((r) => !ended.current.has(r.run_id))
        setLive(new Map(now.map((r) => [r.session_id, r])))
        const ids = now.map((r) => r.run_id).sort().join()
        if (ids !== known) latest.current.onRunsChanged()
        known = ids
        for (const sid of unread()) {
          const next = now.find((r) => r.session_id === sid)
          const tries = next ? 0 : (looks.get(sid) || 0) + 1
          looks.set(sid, tries)
          if (next) resume(sid, next.run_id)
          else if (tries >= NEXT_RUN_POLLS) {
            looks.delete(sid)
            giveBackUnread(sid)
          }
        }
      }
      timer = setTimeout(poll, unread().length ? NEXT_RUN_POLL_MS : LIVE_POLL_MS)
    }
    pollNow.current = poll
    poll()
    return () => { gone = true; clearTimeout(timer) }
  }, [loggedIn, resume, giveBackUnread])

  // Selecting a session loads its history, unless its chat is being recorded.
  useEffect(() => {
    if (loggedIn && activeSession && !streams.current.has(activeSession)) loadMessages(activeSession)
  }, [loggedIn, activeSession, loadMessages])

  // R29 (#58): a live run this screen does not follow yet (a reload, another
  // tab): the stored chat first, then the run's replayed events.
  useEffect(() => {
    const following = streams.current.has(activeSession) ? 'yes' : null
    const ids = new Map([...live].map(([sid, r]) => [sid, r.run_id]))
    const runId = runToReattach(ids, activeSession, following)
    if (!runId || ended.current.has(runId)) return
    resume(activeSession, runId)
  }, [activeSession, live, resume])

  useEffect(() => {
    const all = streams.current
    return () => { for (const s of all.values()) { s.es?.close(); clearTimeout(s.timer) } }
  }, [])

  const run = get(activeSession)

  // Watchdog (R2): a live run that says nothing for a while must not look dead.
  const [quietSeconds, setQuietSeconds] = useState(0)
  useEffect(() => {
    setQuietSeconds(0)
    if (!run.streaming) return undefined
    const t = setInterval(() => {
      const s = streams.current.get(activeSession)
      if (s) setQuietSeconds(Math.floor((Date.now() - s.lastEvent) / 1000))
    }, 1000)
    return () => clearInterval(t)
  }, [run.streaming, activeSession])

  const settled = new Set([...live].filter(([, r]) => ended.current.has(r.run_id)).map(([sid]) => sid))
  return {
    run,
    quietSeconds,
    states: sessionStates(live, runs.current, settled),
    send,
    stop,
    decide,
    revertEdit,
    takeReturned,
  }
}
