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
import React, { useState } from 'react'

export const BUTTON = 'rounded border border-line px-3 py-1 text-[13px] text-ink hover:border-brand-400 disabled:opacity-50 disabled:hover:border-line'
export const FIELD = 'w-full min-w-0 rounded border border-line bg-surface px-2.5 py-1.5 text-[13px] text-ink placeholder:text-ink-muted'

export function Section({ title, intro, children }) {
  return (
    <section className="space-y-2">
      <h2 className="text-[15px] font-semibold text-ink">{title}</h2>
      {intro && <p className="max-w-[65ch] text-xs text-ink-muted">{intro}</p>}
      {children}
    </section>
  )
}

// One setting: what it is on the left, its control on the right. The control
// drops below the words when the panel is narrow.
export function Row({ title, help, children, below = null }) {
  return (
    <div className="border-t border-line py-2.5">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <div className="min-w-[11rem] flex-1">
          <div className="text-[13px] text-ink">{title}</div>
          {help && <div className="max-w-[60ch] text-xs text-ink-muted">{help}</div>}
        </div>
        {children}
      </div>
      {below}
    </div>
  )
}

const TONES = { ok: 'text-success', bad: 'text-danger', wait: 'text-ink-muted' }

export function Status({ tone, children }) {
  return (
    <span className="inline-flex items-baseline gap-1.5 text-[13px] text-ink">
      <span aria-hidden="true" className={TONES[tone]}>{tone === 'bad' ? '▲' : '●'}</span>
      <span>{children}</span>
    </span>
  )
}

// The options a model has, side by side: a handful at most, all visible.
export function Choices({ label, options, selected, onPick }) {
  return (
    <div role="group" aria-label={label} className="flex max-w-full flex-wrap overflow-hidden rounded border border-line">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          aria-pressed={o.value === selected}
          className={`px-2.5 py-1 text-[13px] ${o.value === selected
            ? 'bg-brand-400 font-medium text-brand-fg'
            : 'text-ink-muted hover:text-ink'}`}
          onClick={() => o.value !== selected && onPick(o.value)}
        >{o.label}</button>
      ))}
    </div>
  )
}

// A number that saves when you leave the box or press Enter. Empty means the
// default, which the placeholder names.
export function NumberSetting({ label, value, placeholder, integer = true, onSave }) {
  const [text, setText] = useState(null)
  const [bad, setBad] = useState(false)
  const commit = () => {
    if (text === null) return
    const trimmed = text.trim().replace(/[, ]/g, '')
    const next = trimmed === '' ? null : Number(trimmed)
    if (next !== null && !(next > 0 && (!integer || Number.isInteger(next)))) { setBad(true); return }
    setBad(false)
    setText(null)
    if (next !== (value ?? null)) onSave(next)
  }
  return (
    <div className="w-40">
      <input
        className={FIELD}
        inputMode={integer ? 'numeric' : 'decimal'}
        aria-label={label}
        aria-invalid={bad}
        value={text ?? (value ?? '')}
        placeholder={placeholder}
        onChange={(e) => { setText(e.target.value); setBad(false) }}
        onBlur={commit}
        onKeyDown={(e) => e.key === 'Enter' && e.currentTarget.blur()}
      />
      {bad && <div className="mt-1 text-xs text-danger">Enter a {integer ? 'whole ' : ''}number above 0, or leave it empty.</div>}
    </div>
  )
}
