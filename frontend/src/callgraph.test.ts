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

import { archView, callgraphMermaid, graphView, hasGraphFor } from './callgraph'

describe('callgraphMermaid', () => {
  it('renders nodes and edges', () => {
    const g = {
      nodes: [
        { id: 'main', name: 'main', line: 1, orphan: false },
        { id: 'helper', name: 'helper', line: 4, orphan: false },
      ],
      edges: [['main', 'helper']],
    }
    const m = callgraphMermaid(g)
    expect(m).toContain('flowchart TD')
    expect(m).toContain('main["main"]')
    expect(m).toContain('nmain --> nhelper')
  })

  it('marks orphans', () => {
    const g = {
      nodes: [{ id: 'unused', name: 'unused', line: 9, orphan: true }],
      edges: [],
    }
    expect(callgraphMermaid(g)).toContain('unused["unused ⚠"]:::orphan')
    expect(callgraphMermaid(g)).toContain('classDef orphan')
  })

  it('escapes quotes in names', () => {
    const g = { nodes: [{ id: 'a', name: 'we"ird', line: 1, orphan: false }], edges: [] }
    expect(callgraphMermaid(g)).not.toContain('we"ird')
  })

  it('returns empty string for null/empty graph', () => {
    expect(callgraphMermaid(null)).toBe('')
    expect(callgraphMermaid({ nodes: [], edges: [] })).toBe('')
  })
})

describe('graphView', () => {
  const graph = { nodes: [{ id: 'a', name: 'a', line: 1, orphan: false }], edges: [] }

  it('renders a fresh graph', () => {
    expect(graphView(graph, 'm.py', 'm.py')).toEqual({ kind: 'graph' })
  })

  it('shows stale data as loading, not empty', () => {
    expect(graphView(graph, 'old.py', 'm.py').kind).toBe('loading')
  })

  it('empty graph without error says no symbols', () => {
    const v = graphView({ nodes: [], edges: [] }, 'm.py', 'm.py')
    expect(v).toEqual({ kind: 'empty' })
  })

  it('error beats everything: the message must reach the user', () => {
    const v = graphView(undefined, 'm.py', 'm.py', 'cannot analyze m.py: bad utf-8')
    expect(v).toEqual({ kind: 'error', error: 'cannot analyze m.py: bad utf-8' })
  })
})

describe('hasGraphFor', () => {
  const graph = { nodes: [{ id: 'a', name: 'a', line: 1, orphan: false }], edges: [] }

  it('true when a graph is stored for the active path', () => {
    expect(hasGraphFor(graph, 'm.py', 'm.py')).toBe(true)
  })

  it('true for an empty-node graph: a success is a success', () => {
    expect(hasGraphFor({ nodes: [], edges: [] }, 'm.py', 'm.py')).toBe(true)
  })

  it('false when the stored graph belongs to another path', () => {
    expect(hasGraphFor(graph, 'old.py', 'm.py')).toBe(false)
  })

  it('false with no graph yet', () => {
    expect(hasGraphFor(undefined, undefined, 'm.py')).toBe(false)
  })
})

describe('archView', () => {
  const file = (id: string) => ({ id, name: id, line: 0, orphan: true })
  it('leaves a small project as its files', () => {
    const graph = { nodes: [file('a.py')], edges: [] }
    expect(archView(graph)).toBe(graph)
  })
  it('draws a big one as folders, with one edge between two of them', () => {
    const many = Array.from({ length: 41 }, (_, i) => file(`src/f${i}.py`))
    const view = archView({
      nodes: [...many, file('main.py')],
      edges: [['main.py', 'src/f1.py'], ['main.py', 'src/f2.py'], ['src/f1.py', 'src/f2.py']],
    })
    expect(view.nodes.map((n) => n.name)).toEqual(['src (41 files)', '(top level) (1 file)'])
    expect(view.edges).toEqual([['(top level)', 'src']])
  })
})
