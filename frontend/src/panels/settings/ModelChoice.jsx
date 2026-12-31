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
import React, { useId, useState } from 'react'
import { describe, factsFor, modelGroups, modelName } from '../../settingsModel'
import { BUTTON, FIELD } from './parts.jsx'

const SEARCH_FROM = 8

// The list a model is picked from. `extras` are the choices that are not a
// model ("Same as your model", "Off") and sit above the list.
export function ModelList({ cfg, listings, value, extras = [], needImages = false, onPick, onClose }) {
  const [query, setQuery] = useState('')
  const [typed, setTyped] = useState(null)
  const total = modelGroups(cfg, listings).reduce((n, g) => n + g.rows.length, 0)
  const groups = modelGroups(cfg, listings, query)
  const silent = Object.entries(listings || {}).filter(([, e]) => e.configured && e.models.length === 0)
  const rowClass = (on) => `block w-full rounded px-2.5 py-1.5 text-left hover:bg-neutral-800 ${on ? 'bg-neutral-800' : ''}`
  return (
    <div
      className="mt-2 rounded border border-line bg-canvas p-2"
      onKeyDown={(e) => { if (e.key === 'Escape') { e.stopPropagation(); onClose() } }}
    >
      {total > SEARCH_FROM && (
        <input className={`${FIELD} mb-2`} autoFocus aria-label="Search models" placeholder="Search models"
          value={query} onChange={(e) => setQuery(e.target.value)} />
      )}
      <div className="max-h-80 overflow-y-auto">
        {!query && extras.map((x) => (
          <button key={x.label} type="button" className={rowClass(x.on)} onClick={() => onPick(x.value)}>
            <span className="text-[13px] text-ink">{x.label}</span>
            {x.help && <span className="block text-xs text-ink-muted">{x.help}</span>}
          </button>
        ))}
        {listings === null && <p className="px-2.5 py-1.5 text-xs text-ink-muted">Asking your connections for their models</p>}
        {groups.map((g) => (
          <div key={g.provider}>
            <div className="px-2.5 pb-0.5 pt-2 text-xs font-semibold text-ink-muted">{g.label}</div>
            {g.rows.map((r) => (
              <button key={r.ref} type="button" title={r.ref} aria-current={r.ref === value}
                className={rowClass(r.ref === value && !extras.some((x) => x.on))} onClick={() => onPick(r.ref)}>
                <span className="text-[13px] text-ink">{r.name}</span>
                <span className="block text-xs text-ink-muted">
                  {needImages && r.facts?.images === false
                    ? "Can't read images."
                    : describe(r.facts) || 'The provider gives no details about this model.'}
                </span>
              </button>
            ))}
          </div>
        ))}
        {listings && groups.length === 0 && (
          <p className="px-2.5 py-1.5 text-xs text-ink-muted">
            {query ? `No model matches "${query}".` : 'No models yet. Add a connection below first.'}
          </p>
        )}
        {!query && silent.length > 0 && (
          <p className="px-2.5 pt-2 text-xs text-ink-muted">
            Some connections don't share a list of their models. Type the model's name for those.
          </p>
        )}
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2 border-t border-line pt-2">
        {typed === null ? (
          <button type="button" className="text-xs text-accent hover:underline" onClick={() => setTyped('')}>Type a model name</button>
        ) : (
          <form className="flex min-w-0 flex-1 flex-wrap gap-2" onSubmit={(e) => {
            e.preventDefault()
            if (/^[^:\s]+:\S+$/.test(typed.trim())) onPick(typed.trim())
          }}>
            <input className={`${FIELD} flex-1`} autoFocus aria-label="Model name" placeholder="connection:model, for example openai:gpt-5"
              value={typed} onChange={(e) => setTyped(e.target.value)} />
            <button type="submit" className={BUTTON} disabled={!/^[^:\s]+:\S+$/.test(typed.trim())}>Use this model</button>
          </form>
        )}
        <button type="button" className="ml-auto text-xs text-ink-muted hover:text-ink" onClick={onClose}>Close</button>
      </div>
    </div>
  )
}

// A button that names the current choice and opens the list under its row.
export function useModelChoice({ cfg, listings, value, extras = [], label, needImages, onPick, onOpen }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  const current = extras.find((x) => x.on)?.label ?? (value ? modelName(value, listings) : 'Choose')
  return {
    button: (
      <button type="button" aria-expanded={open} aria-controls={id} aria-label={`${label}: ${current}`}
        title={value || undefined}
        className={`${BUTTON} flex w-56 max-w-full items-center justify-between gap-2 text-left`}
        onClick={() => { if (!open) onOpen?.(); setOpen(!open) }}>
        <span className="truncate">{current}</span>
        <span aria-hidden="true" className="text-ink-muted">{open ? '▴' : '▾'}</span>
      </button>
    ),
    list: open ? (
      <div id={id}>
        <ModelList cfg={cfg} listings={listings} value={value} extras={extras} needImages={needImages}
          onClose={() => setOpen(false)} onPick={(v) => { setOpen(false); onPick(v) }} />
      </div>
    ) : null,
  }
}

// The exact facts, for whoever wants them.
export function ModelDetails({ model, listings }) {
  const facts = factsFor(model, listings)
  const number = (n) => (n ? `${n.toLocaleString('en-US')} tokens` : 'not reported')
  return (
    <details className="text-xs text-ink-muted">
      <summary className="cursor-pointer text-accent">Details</summary>
      <dl className="mt-1.5 grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-0.5">
        <dt>Full name</dt><dd className="break-all text-ink">{model}</dd>
        <dt>Memory</dt><dd className="text-ink">{number(facts?.context)}</dd>
        <dt>Longest answer</dt><dd className="text-ink">{number(facts?.max_output)}</dd>
      </dl>
    </details>
  )
}
