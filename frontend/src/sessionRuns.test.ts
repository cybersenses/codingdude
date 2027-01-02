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
  IDLE_RUN, WAITING_ASK, WAITING_GATE, applyEvent, dropRestored, endRun, resumeRun, sessionStates,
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
