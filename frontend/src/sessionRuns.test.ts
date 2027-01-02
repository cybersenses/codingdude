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
import { describe, expect, it } from 'vitest'
import {
  IDLE_RUN, WAITING_ASK, WAITING_GATE, applyEvent, dropRestored, endRun, giveBack, queueMessage, resumeRun, sessionStates,
  startRun, turnsFrom, type SessionRun,
} from './sessionRuns'

const play = (run: SessionRun, ...events: Record<string, unknown>[]) =>
  events.reduce((r, ev, i) => applyEvent(r, ev as never, i + 1), run)
const text = (run: SessionRun) => run.messages[run.messages.length - 1].text

describe('one run', () => {
  it('streams into the answer and ends it', () => {
    const run = play(startRun(IDLE_RUN, 'hi'),
      { type: 'TEXT_MESSAGE_CONTENT', delta: 'a' }, { type: 'TEXT_MESSAGE_CONTENT', delta: 'b' })
    expect(run.messages.map((m) => m.text)).toEqual(['hi', 'ab'])
    expect(run.streaming).toBe(true)
    const done = play(run, { type: 'RUN_FINISHED', files_changed: false, load_problems: ['x.py'] })
    expect(done).toMatchObject({
      streaming: false, status: 'finished', changedNothing: true, loadProblems: ['x.py'] })
    expect(done.messages.some((m) => m.streaming)).toBe(false)
  })

  it('forgets the last run\'s findings when the next one starts, not the chat', () => {
    const done = play(startRun(IDLE_RUN, 'one'), { type: 'RUN_ERROR', message: 'boom' })
    expect(done).toMatchObject({ status: 'error: boom', error: 'boom' })
    const next = startRun(done, 'two')
    expect(next).toMatchObject({ status: 'running', error: '' })
    expect(next.messages).toHaveLength(4)
  })

  it('waits for an answer, gives every question its own card, and goes on', () => {
    const asked = play(startRun(IDLE_RUN, 'hi'), { type: 'ASK_USER', questions: [1] })
    expect(asked.status).toBe(WAITING_ASK)
    const first = asked.messages[1].ask
    const answered = play(asked, { type: 'ASK_USER_RESOLVED' })
    expect(answered).toMatchObject({ status: 'running' })
    expect(answered.messages[1].ask).toBeNull()
    const again = applyEvent(answered, { type: 'ASK_USER', questions: [2] }, 7)
    expect(again.messages[1].ask?.id).not.toBe(first?.id)
  })

  it('keeps a pending approval when another tool finishes', () => {
    const gated = play(startRun(IDLE_RUN, 'hi'),
      { type: 'TOOL_CALL_START', tool_name: 'shell', args: '{"command": "git push"}' },
      { type: 'TOOL_CALL_START', tool_name: 'read_file', args: '{"path": "a"}' },
      { type: 'GATE_REQUEST', command: 'git push' },
      { type: 'TOOL_CALL_END', tool_name: 'read_file', result: 'x' })
    expect(gated.status).toBe(WAITING_GATE)
    expect(gated.messages[1].gate).toBe('git push')
    expect(play(gated, { type: 'TOOL_CALL_END', tool_name: 'shell' }).messages[1].gate).toBeNull()
  })

  it('takes cards away when it is stopped', () => {
    const run = endRun(play(startRun(IDLE_RUN, 'hi'), { type: 'ASK_USER', questions: [1] }), 'stopped')
    expect(run.messages[1]).toMatchObject({ ask: null, streaming: false })
  })
})

describe('a run this screen did not start', () => {
  const history = [
    { role: 'user' as const, text: 'old' }, { role: 'assistant' as const, text: 'done' },
    { role: 'user' as const, text: 'now' }, { role: 'assistant' as const, text: 'so far' },
  ]

  it('does not show twice what the replay repeats', () => {
    const run = dropRestored(resumeRun(IDLE_RUN, history, 'now', 'r'))
    const live = play(run, { type: 'TEXT_MESSAGE_CONTENT', delta: 'so far' })
    expect(live.messages.map((m) => m.text)).toEqual(['old', 'done', 'now', 'so far'])
  })

  it('keeps the loaded part when the replay starts later', () => {
    const live = play(resumeRun(IDLE_RUN, history, 'now', 'r'), { type: 'TEXT_MESSAGE_CONTENT', delta: ' and more' })
    expect(live.messages.map((m) => m.text)).toEqual(['old', 'done', 'now', 'so far', ' and more'])
  })

  it('shows the words of a run that stored nothing yet', () => {
    const run = resumeRun(IDLE_RUN, history.slice(0, 2), 'now', 'r')
    expect(run.messages.map((m) => m.text)).toEqual(['old', 'done', 'now', ''])
    expect(text(run)).toBe('')
  })
})

describe('sessionStates', () => {
  const live = new Map([
    ['a', { run_id: '1', session_id: 'a' }], ['b', { run_id: '2', session_id: 'b', waiting: 'ask' }]])

  it('says which sessions work and which wait, also those from elsewhere', () => {
    expect([...sessionStates(live, new Map(), new Set())]).toEqual([['a', 'working'], ['b', 'waiting']])
  })

  it('believes its own connection over the older list', () => {
    const own = play(startRun(IDLE_RUN, 'x'), { type: 'GATE_REQUEST', command: 'c' })
    const runs = new Map([['a', own], ['b', endRun(own, 'finished')]])
    expect([...sessionStates(live, runs, new Set(['b']))]).toEqual([['a', 'waiting']])
  })
})

it('turnsFrom keeps tool calls with the answer they led to', () => {
  expect(turnsFrom([
    { kind: 'request', parts: [{ part_kind: 'user-prompt', content: 'q' }] },
    { kind: 'response', parts: [{ part_kind: 'tool-call', tool_name: 't' }] },
    { kind: 'request', parts: [{ part_kind: 'tool-return', tool_name: 't', content: { a: 1 } }] },
    { kind: 'response', parts: [{ part_kind: 'text', content: 'done' }] },
  ])).toEqual([
    { role: 'user', text: 'q' },
    { role: 'assistant', text: 'done', toolEvents: [{ tool_name: 't', result: '{"a":1}' }] },
  ])
})

describe('a message to a working session (#505)', () => {
  const working = play(startRun(IDLE_RUN, 'build it'), { type: 'TEXT_MESSAGE_CONTENT', delta: 'on it' })
  const sent = queueMessage(working, { id: 'a', text: 'use tabs' })

  it('waits once, then sits between what was said before and after it', () => {
    const echoed = play(sent, { type: 'USER_MESSAGE', id: 'a', text: 'use tabs' })
    expect(echoed.queued).toHaveLength(1)
    const read = play(echoed, { type: 'USER_MESSAGE_READ', id: 'a', text: 'use tabs' },
      { type: 'TEXT_MESSAGE_CONTENT', delta: 'tabs' })
    expect(read.queued).toEqual([])
    expect(read.messages.map((m) => m.text)).toEqual(['build it', 'on it', 'use tabs', 'tabs'])
    expect(read.messages.map((m) => Boolean(m.streaming))).toEqual([false, false, false, true])
    expect(play(read, { type: 'USER_MESSAGE', id: 'a', text: 'use tabs' }).queued).toEqual([])
    expect(play(read, { type: 'USER_MESSAGE_READ', id: 'a', text: 'use tabs' }).messages).toHaveLength(4)
  })

  it('leaves no empty answer between two messages read together', () => {
    const both = play(sent, { type: 'USER_MESSAGE', id: 'b', text: 'and docs' },
      { type: 'USER_MESSAGE_READ', id: 'a', text: 'use tabs' },
      { type: 'USER_MESSAGE_READ', id: 'b', text: 'and docs' })
    expect(both.messages.map((m) => m.text)).toEqual(['build it', 'on it', 'use tabs', 'and docs', ''])
  })

  it('does not take away the question it did not answer', () => {
    const asked = play(working, { type: 'ASK_USER', questions: [1] }, { type: 'USER_MESSAGE', id: 'a', text: 'x' })
    expect(asked.status).toBe(WAITING_ASK)
    expect(asked.messages[1].ask).toBeTruthy()
  })

  it('goes back to the message box on a stop, in order, with its picture', () => {
    const two = queueMessage(sent, { id: 'b', text: 'see this', image: { b64: 'x' }, nextRun: true })
    const stopped = play(two, { type: 'RUN_CANCELLED' })
    expect(stopped).toMatchObject({ queued: [], returned: { text: 'use tabs\n\nsee this', image: { b64: 'x' } } })
    expect(giveBack(two, 'a')).toMatchObject({ queued: [{ id: 'b' }], returned: { text: 'use tabs' } })
  })

  it('stays listed when the run ends first, until the run it starts is here', () => {
    const over = play(queueMessage(sent, { id: 'b', text: 'two' }), { type: 'RUN_FINISHED' })
    expect(over).toMatchObject({ streaming: false, returned: null })
    expect(over.queued).toHaveLength(2)
    const next = resumeRun(over, [{ role: 'user', text: 'build it' }], 'use tabs', 'r2')
    expect(next.queued.map((q) => q.id)).toEqual(['b'])
    expect(next.messages.map((m) => m.text)).toEqual(['build it', 'use tabs', ''])
  })
})
