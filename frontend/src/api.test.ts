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
import { keptOpen } from './api'

describe('keptOpen', () => {
  it('reads the reason out of a 409, and only a 409', () => {
    expect(keptOpen(new Error('409 Conflict: {"detail":"NEEDS_WORK - a: b"}'))).toBe('NEEDS_WORK - a: b')
    expect(keptOpen(new Error('409 Conflict: plain'))).toBe('plain')
    expect(keptOpen(new Error('404 Not Found: {"detail":"no such ticket"}'))).toBeNull()
    expect(keptOpen('nothing')).toBeNull()
  })
})
