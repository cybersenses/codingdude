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
// #504: what the screen knows about each session's run. Several sessions can
// work at once, so nothing here is "the" run: every session has its own
// messages, status and questions, and App shows the selected one. Pure, so the
// rules are testable without React; useSessionRuns.js owns the connections.
import { clearPendingPrompts } from './askUser'
import { changedNoFiles, loadProblems, takeover, type TraceEvent } from './runs'

export interface ChatMessage {
  role: 'user' | 'assistant'
  text: string
  streaming?: boolean
  toolEvents?: { tool_name: string; result?: unknown }[]
  inFlight?: Record<string, string>
  edits?: { path: unknown; before: unknown; after: unknown }[]
  ask?: { questions: unknown[]; answered: boolean; id: number } | null
  gate?: string | null
  review?: unknown
  /** Loaded from the server while the run was live; its replay replaces it. */
  restored?: boolean
  /** #505: the id of a message sent while the agent was working. */
  sentId?: string
}

/** #505: a message the agent has not read yet. `nextRun`: it has an image, so
 * it starts a run of its own when this one ends. */
export interface QueuedMessage { id: string; text: string; nextRun?: boolean; image?: unknown }

export interface SessionRun {
  messages: ChatMessage[]
  runId: string | null
  streaming: boolean
  status: string
  error: string
  hasChanges: boolean
  changedNothing: boolean
  takeovers: string[]
  loadProblems: string[]
  queued: QueuedMessage[]
  /** Unread when the run was stopped: goes back into the message box. */
  returned: { text: string; image?: unknown } | null
}

export const IDLE_RUN: SessionRun = {
  messages: [], runId: null, streaming: false, status: 'idle', error: '',
  hasChanges: false, changedNothing: false, takeovers: [], loadProblems: [],
  queued: [], returned: null,
}

const TERMINAL = ['RUN_FINISHED', 'RUN_ERROR', 'RUN_CANCELLED', 'WORKER_HALTED']
export const isTerminal = (ev: TraceEvent): boolean => TERMINAL.includes(ev.type)

export const WAITING_GATE = 'waiting for approval'
export const WAITING_ASK = 'waiting for your answer'

const answerSlot = (): ChatMessage => ({ role: 'assistant', text: '', streaming: true, toolEvents: [] })

/** The user sent a message: show it, with an empty answer to stream into. */
export function startRun(run: SessionRun, prompt: string): SessionRun {
  return {
    ...run, ...IDLE_RUN, hasChanges: run.hasChanges, returned: run.returned,
    messages: [...run.messages, { role: 'user', text: prompt }, answerSlot()],
    streaming: true, status: 'running',
  }
}

/** This screen meets a run it did not start (a reload, another tab). The
 * server replays the run from its first event, so what the history already has
 * of this run is only kept until that replay arrives. */
export function resumeRun(
  run: SessionRun, history: ChatMessage[], prompt: string, runId: string,
): SessionRun {
  let at = -1
  history.forEach((m, i) => { if (m.role === 'user' && m.text === prompt) at = i })
  const before = at < 0 ? [...history, { role: 'user' as const, text: prompt }] : history.slice(0, at + 1)
  const sofar = at < 0 ? [] : history.slice(at + 1).map((m) => ({ ...m, restored: true }))
  return {
    ...run, ...IDLE_RUN, hasChanges: run.hasChanges, returned: run.returned,
    // A message the last run never read may be what started this one.
    queued: run.queued.filter((q) => q.text !== prompt),
    messages: [...before, ...sofar, answerSlot()], runId, streaming: true, status: 'running',
  }
}

/** The replay begins at the run's first event: drop what it will repeat. A
 * long run's replay begins later, and then the loaded part is the only copy. */
export function dropRestored(run: SessionRun): SessionRun {
  return run.messages.some((m) => m.restored)
    ? { ...run, messages: run.messages.filter((m) => !m.restored) } : run
}

/** The run is over, or this screen lost it: no cursor, no question to answer. */
export function endRun(run: SessionRun, status: string, error = ''): SessionRun {
  return {
    ...run, streaming: false, status, error,
    messages: clearPendingPrompts(run.messages).map((m) => (m.streaming ? { ...m, streaming: false } : m)),
  }
}

/** #505: show a message the working agent will read at its next step. */
export function queueMessage(run: SessionRun, message: QueuedMessage): SessionRun {
  const known = run.queued.some((q) => q.id === message.id)
    || run.messages.some((m) => m.sentId === message.id)
  return known ? run : { ...run, queued: [...run.queued, message] }
}

/** Unread messages go back to the message box: all of them, or only one. */
export function giveBack(run: SessionRun, id?: string): SessionRun {
  const back = run.queued.filter((q) => !id || q.id === id)
  if (!back.length) return run
  return {
    ...run,
    queued: run.queued.filter((q) => !back.includes(q)),
    returned: {
      text: [run.returned?.text, ...back.map((q) => q.text)].filter(Boolean).join('\n\n'),
      image: run.returned?.image || back.find((q) => q.image)?.image,
    },
  }
}

/** The agent reads it now: it takes its place in the chat, and what the agent
 * says from here on is a new answer below it. */
function readMessage(run: SessionRun, id: string, text: string): SessionRun {
  const queued = run.queued.filter((q) => q.id !== id)
  if (run.messages.some((m) => m.sentId === id)) return { ...run, queued }
  const last = run.messages[run.messages.length - 1]
  const unused = last?.streaming && !last.text && !last.toolEvents?.length && !last.edits?.length
  const before = unused
    ? run.messages.slice(0, -1) : run.messages.map((m) => (m.streaming ? { ...m, streaming: false } : m))
  return { ...run, queued, messages: [...before, { role: 'user', text, sentId: id }, answerSlot()] }
}

function endCommand(msg: ChatMessage, ev: TraceEvent): ChatMessage {
  const name = String(ev.tool_name)
  const next = { ...msg, toolEvents: [...(msg.toolEvents || []), { tool_name: name, result: ev.result }] }
  // Clear the gate only when the gated command itself completed — not when a
  // sibling tool finished while the gate was pending.
  let started = (msg.inFlight || {})[name] || ''
  try { started = JSON.parse(started).command || started } catch { /* plain text args */ }
  if (msg.gate && started
    && (started === msg.gate || started.includes(msg.gate) || msg.gate.includes(started))) next.gate = null
  return next
}

/** One event of a run. `askId` is a fresh number per question: it is the
 * card's React key, so a second question gets a card that can be answered. */
export function applyEvent(run: SessionRun, ev: TraceEvent, askId = 0): SessionRun {
  const last = run.messages[run.messages.length - 1]
  const edit = (msg: Partial<ChatMessage>, rest: Partial<SessionRun> = {}): SessionRun => ({
    ...run, ...rest, messages: last ? [...run.messages.slice(0, -1), { ...last, ...msg }] : run.messages,
  })
  switch (ev.type) {
    case 'TEXT_MESSAGE_CONTENT':
      return edit({ text: (last?.text ?? '') + String(ev.delta ?? '') })
    case 'TOOL_CALL_START':
      return edit({ inFlight: { ...(last?.inFlight || {}), [String(ev.tool_name)]: String(ev.args || '') } })
    case 'TOOL_CALL_END':
      return edit(last ? endCommand(last, ev) : {}, {
        hasChanges: run.hasChanges || ev.tool_name === 'edit_file' || ev.tool_name === 'write_file',
      })
    case 'EDIT_APPLIED':
      return edit({ edits: [...(last?.edits || []), { path: ev.path, before: ev.before, after: ev.after }] })
    case 'GATE_REQUEST':
      return edit({ gate: String(ev.command) }, { status: WAITING_GATE })
    case 'GATE_RESOLVED':
      return edit({ gate: null }, { status: 'running' })
    case 'ASK_USER':
      return edit(
        { ask: { questions: (ev.questions as unknown[]) || [], answered: false, id: askId } },
        { status: WAITING_ASK })
    case 'ASK_USER_RESOLVED':
      return edit({ ask: null }, { status: 'running' })
    case 'REVIEW_FINDINGS':
      return edit({ review: ev.findings })
    case 'MODEL_FAILOVER': {
      const line = takeover(ev)
      return line && !run.takeovers.includes(line) ? { ...run, takeovers: [...run.takeovers, line] } : run
    }
    case 'USER_MESSAGE':
      return queueMessage(run, { id: String(ev.id), text: String(ev.text), nextRun: Boolean(ev.next_run) })
    case 'USER_MESSAGE_READ':
      return readMessage(run, String(ev.id), String(ev.text))
    // Unread messages stay listed here: the server starts the next run with them.
    case 'RUN_ERROR':
      return endRun(run, `error: ${ev.message || ''}`, String(ev.message || 'run error'))
    // #295: the operator pulled AGENT_STOP — stopped, not failed, not finished.
    case 'WORKER_HALTED':
    case 'RUN_CANCELLED':
      return giveBack(endRun(run, 'stopped'))
    case 'RUN_FINISHED':
      return {
        ...endRun(run, 'finished'), changedNothing: changedNoFiles(ev), loadProblems: loadProblems(ev),
      }
    default:
      return run
  }
}

export interface LiveRun { run_id: string; session_id: string; waiting?: string }
export type SessionState = 'working' | 'waiting'

/** What the session list shows. This screen's own connection is newer than the
 * server's list of live runs, which is asked for every few seconds. */
export function sessionStates(
  live: Map<string, LiveRun>, runs: Map<string, SessionRun>, followed: Set<string>,
): Map<string, SessionState> {
  const out = new Map<string, SessionState>()
  for (const [id, run] of live) out.set(id, run.waiting ? 'waiting' : 'working')
  for (const [id, run] of runs) {
    if (run.streaming) out.set(id, run.status.startsWith('waiting') ? 'waiting' : 'working')
    else if (followed.has(id)) out.delete(id)
  }
  return out
}

/** Rebuild the chat from stored messages, tool calls included, so a resumed
 * session shows what happened instead of just prose (L11). */
export function turnsFrom(raw: { kind?: string; parts?: Record<string, unknown>[] }[]): ChatMessage[] {
  const turns: ChatMessage[] = []
  let tools: { tool_name: string; result?: unknown }[] = []
  const flush = (text: string) => {
    turns.push({ role: 'assistant', text, toolEvents: tools })
    tools = []
  }
  for (const m of raw) {
    for (const p of m.parts || []) {
      if (p.part_kind === 'user-prompt') {
        if (tools.length) flush('')
        turns.push({ role: 'user', text: p.content as string })
      } else if (p.part_kind === 'tool-call') {
        tools.push({ tool_name: String(p.tool_name) })
      } else if (p.part_kind === 'tool-return') {
        const t = tools.find((x) => x.tool_name === p.tool_name && x.result === undefined)
        if (t) t.result = typeof p.content === 'string' ? p.content : JSON.stringify(p.content)
      } else if (p.part_kind === 'text' && m.kind === 'response') {
        flush(String(p.content))
      }
    }
  }
  if (tools.length) flush('')
  return turns
}
