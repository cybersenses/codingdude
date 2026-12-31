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
import { changedNoFiles, groupEventsByRun, loadProblems, pickRunId, takeover, type TraceEvent } from './runs'

const ev = (run_id: string | undefined, type: string, ts = '2026-09-19T12:00:00'): TraceEvent => ({
  run_id,
  type,
  ts,
})

describe('groupEventsByRun', () => {
  it('groups events by run_id preserving in-run order', () => {
    const groups = groupEventsByRun([
      ev('a', 'RUN_STARTED'),
      ev('b', 'RUN_STARTED'),
      ev('a', 'TOOL_CALL_END'),
      ev(undefined, 'LEGACY'),
    ])
    expect(Object.keys(groups)).toEqual(['a', 'b', '(unattributed)'])
    expect(groups['a'].map((e) => e.type)).toEqual(['RUN_STARTED', 'TOOL_CALL_END'])
    expect(groups['(unattributed)']).toHaveLength(1)
  })

  it('returns empty object for no events', () => {
    expect(groupEventsByRun([])).toEqual({})
  })
})

describe('pickRunId', () => {
  it('keeps the user selection when it still has events', () => {
    const groups = groupEventsByRun([ev('a', 'X'), ev('b', 'Y')])
    expect(pickRunId(groups, 'a')).toBe('a')
  })
  it('falls back to the first-listed run (newest in API order) otherwise', () => {
    const groups = groupEventsByRun([ev('a', 'X'), ev('b', 'Y')])
    expect(pickRunId(groups, 'gone')).toBe('a')
    expect(pickRunId(groups, null)).toBe('a')
  })
  it('returns null when there are no runs', () => {
    expect(pickRunId({}, null)).toBeNull()
  })
})

describe('changedNoFiles', () => {
  it('is true only when a finished run is known to have changed nothing', () => {
    const done = ev('a', 'RUN_FINISHED')
    expect(changedNoFiles({ ...done, files_changed: false })).toBe(true)
    expect(changedNoFiles({ ...done, files_changed: true })).toBe(false)
    expect(changedNoFiles(done)).toBe(false)
    expect(changedNoFiles({ ...ev('a', 'RUN_ERROR'), files_changed: false })).toBe(false)
  })
})

describe('loadProblems', () => {
  it('lists what the finished run left broken, and nothing otherwise', () => {
    const done = ev('a', 'RUN_FINISHED')
    expect(loadProblems({ ...done, load_problems: ['a.py: why'] })).toEqual(['a.py: why'])
    expect(loadProblems(done)).toEqual([])
    expect(loadProblems({ ...ev('a', 'RUN_ERROR'), load_problems: ['a.py: why'] })).toEqual([])
  })
})

describe('takeover', () => {
  it('names both models, and is silent on anything else', () => {
    const ev = { type: 'MODEL_FAILOVER', model: 'qwen4', backup: 'deepseek-flash' } as TraceEvent
    const line = takeover(ev)
    expect(line).toContain('did not answer, so your backup')
    expect(line?.toLowerCase()).toContain('qwen4')
    expect(line?.toLowerCase()).toContain('deepseek')
    expect(takeover({ type: 'RUN_FINISHED' } as TraceEvent)).toBeNull()
  })
})
