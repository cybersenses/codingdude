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
import React, { useEffect, useState } from 'react'
import { call } from '../../api'
import {
  connectionName, connectionState, connectionUrl, isLocal, isLocalUrl, jobsUsing,
} from '../../settingsModel'
import { BUTTON, Choices, FIELD, Row, Section, Status } from './parts.jsx'

const PRIMARY = 'rounded bg-brand-400 px-3 py-1 text-[13px] font-medium text-brand-fg hover:opacity-90 disabled:opacity-50'

function Labelled({ label, help, children }) {
  return (
    <label className="block">
      <span className="text-[13px] text-ink">{label}</span>
      {help && <span className="block text-xs text-ink-muted">{help}</span>}
      <span className="mt-1 block">{children}</span>
    </label>
  )
}

// Z.AI sells keys two ways, and each kind only works at its own address.
function ZaiPlan({ cfg, apply }) {
  const url = cfg.models.fallback_base_url || ''
  const options = [
    { value: '', label: 'Pay as you go' },
    { value: cfg.coding_plan_url, label: 'GLM Coding Plan' },
  ]
  if (url && url !== cfg.coding_plan_url) options.push({ value: url, label: 'Custom address' })
  return (
    <div className="space-y-1">
      <div className="text-[13px] text-ink">Which kind of Z.AI key is it?</div>
      <Choices label="Z.AI plan" options={options} selected={url}
        onPick={(v) => apply({ fallback_base_url: v || null }, 'Z.AI plan changed.')} />
      {options.length > 2 && <div className="break-all text-xs text-ink-muted">{url}</div>}
    </div>
  )
}

function Editor({ cfg, name, state, busy, onSave, onCheck, onRemove, apply }) {
  const def = cfg.provider_defs?.[name] || {}
  const [key, setKey] = useState('')
  const [url, setUrl] = useState(def.base_url || '')
  const [envVar, setEnvVar] = useState(def.env_var || '')
  const [removing, setRemoving] = useState(false)
  const catalog = cfg.provider_catalog?.find((e) => e.name === name)
  const hasKey = !!cfg.providers?.[name]
  const jobs = jobsUsing(cfg, name)
  const patch = {}
  if (key.trim()) patch.api_key = key.trim()
  if (url.trim() !== (def.base_url || '')) patch.base_url = url.trim() || null
  if (envVar.trim() !== (def.env_var || '')) patch.env_var = envVar.trim() || null
  return (
    <form className="mt-3 space-y-3 rounded border border-line bg-canvas p-3" onSubmit={async (e) => {
      e.preventDefault()
      if (await onSave(name, patch)) setKey('')
    }}>
      {state.text === 'Not running' && (
        <p className="text-xs text-ink-muted">Nothing answers at {connectionUrl(cfg, name)}. Start the server, then press Check again.</p>
      )}
      <Labelled label="Key" help={hasKey ? 'A key is saved. Paste a new one to replace it.' : isLocal(cfg, name) ? 'Servers on your own computer usually need none.' : null}>
        <input type="password" autoComplete="off" className={FIELD} value={key} onChange={(e) => setKey(e.target.value)} />
      </Labelled>
      {catalog?.key_url && <KeyLink entry={catalog} />}
      {name === 'zai' && <ZaiPlan cfg={cfg} apply={apply} />}
      <details>
        <summary className="cursor-pointer text-xs text-accent">Address and other details</summary>
        <div className="mt-2 space-y-3">
          <Labelled label="Address" help="Leave empty to use the provider's normal address.">
            <input className={FIELD} value={url} placeholder={catalog?.base_url || ''} onChange={(e) => setUrl(e.target.value)} />
          </Labelled>
          <Labelled label="Environment variable" help="If this variable is set on your computer, its key is used instead of the saved one.">
            <input className={FIELD} value={envVar} placeholder={catalog?.env_var || ''} onChange={(e) => setEnvVar(e.target.value)} />
          </Labelled>
          {hasKey && <button type="button" className={BUTTON} disabled={busy} onClick={() => onSave(name, { api_key: null })}>Forget the saved key</button>}
        </div>
      </details>
      <div className="flex flex-wrap gap-2">
        <button type="submit" className={PRIMARY} disabled={busy || Object.keys(patch).length === 0}>Save connection</button>
        <button type="button" className={BUTTON} disabled={busy} onClick={() => onCheck(name)}>{busy ? 'Checking' : 'Check again'}</button>
        <button type="button" className={`${BUTTON} ml-auto`} disabled={busy} onClick={() => setRemoving(true)}>Remove</button>
      </div>
      {removing && (
        <div className="space-y-2 border-t border-line pt-3 text-[13px] text-ink">
          <p>
            Remove {connectionName(cfg, name)}{hasKey ? ' and its saved key' : ''}? This can't be undone.
            {jobs.length > 0 && ` It is used for ${jobs.join(', ')}. Those stop working until you choose another model.`}
          </p>
          <div className="flex gap-2">
            <button type="button" className={`${BUTTON} text-danger`} disabled={busy} onClick={() => onRemove(name)}>Remove connection</button>
            <button type="button" className={BUTTON} onClick={() => setRemoving(false)}>Keep it</button>
          </div>
        </div>
      )}
    </form>
  )
}

function KeyLink({ entry }) {
  return (
    <a className="inline-block text-xs text-accent hover:underline" href={entry.key_url} target="_blank" rel="noreferrer">
      Get a key from {entry.label}
    </a>
  )
}

function AddConnection({ cfg, busy, apply, onConnect, onClose }) {
  const [servers, setServers] = useState(null)
  const [picked, setPicked] = useState('')
  const [form, setForm] = useState({ label: '', key: '', url: '' })
  useEffect(() => {
    let alive = true
    call('/config/local-servers')
      .then((r) => { if (alive) setServers(r.servers) })
      .catch(() => { if (alive) setServers([]) })
    return () => { alive = false }
  }, [])
  const online = (cfg.provider_catalog || []).filter((e) => e.needs_key && !(e.name in (cfg.providers || {})))
  const entry = online.find((e) => e.name === picked)
  const custom = picked === 'custom'
  const slug = form.label.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '')
  const taken = custom && slug in (cfg.providers || {})
  const insecure = custom && form.url.trim().startsWith('http://') && !isLocalUrl(form.url.trim())
  const ready = custom ? slug && !taken && !insecure && /^https?:\/\/\S+$/.test(form.url.trim()) : entry && form.key.trim()
  const set = (patch) => setForm({ ...form, ...patch })
  return (
    <div className="space-y-4 rounded border border-line bg-canvas p-3">
      <div className="space-y-2">
        <h3 className="text-[13px] font-semibold text-ink">On this computer</h3>
        {servers === null && <p className="text-xs text-ink-muted">Looking for model servers</p>}
        {servers?.length === 0 && (
          <p className="text-xs text-ink-muted">No other model server is running. Start one, such as Ollama or LM Studio, and open this again.</p>
        )}
        {servers?.map((s) => (
          <div key={s.name} className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[13px] text-ink">{s.label}, {s.models} model{s.models === 1 ? '' : 's'}</span>
            <button type="button" className={BUTTON} disabled={busy}
              onClick={() => onConnect(s.name in (cfg.providers || {}) ? `${s.name}-2` : s.name, { base_url: s.base_url })}>Connect</button>
          </div>
        ))}
      </div>
      <form className="space-y-3" onSubmit={(e) => {
        e.preventDefault()
        if (custom) onConnect(slug, { base_url: form.url.trim(), ...(form.key.trim() ? { api_key: form.key.trim() } : {}) })
        else onConnect(entry.name, { api_key: form.key.trim(), base_url: entry.base_url, env_var: entry.env_var })
      }}>
        <h3 className="text-[13px] font-semibold text-ink">Online</h3>
        <select className={FIELD} aria-label="Online service" value={picked}
          onChange={(e) => { setPicked(e.target.value); setForm({ label: '', key: '', url: '' }) }}>
          <option value="">Choose a service</option>
          {online.map((e) => <option key={e.name} value={e.name}>{e.label}</option>)}
          <option value="custom">Another server</option>
        </select>
        {custom && (
          <>
            <Labelled label="Name" help="Whatever you want to call it.">
              <input className={FIELD} value={form.label} onChange={(e) => set({ label: e.target.value })} />
            </Labelled>
            {taken && <p className="text-xs text-danger">You already have a connection with this name.</p>}
            <Labelled label="Address" help="The server's OpenAI-compatible address. It usually ends in /v1.">
              <input className={FIELD} value={form.url} placeholder="https://example.com/v1" onChange={(e) => set({ url: e.target.value })} />
            </Labelled>
            {insecure && <p className="text-xs text-danger">Use an address that starts with https://. Plain http only works for servers on this computer.</p>}
          </>
        )}
        {(entry || custom) && (
          <Labelled label={custom ? 'Key, if it needs one' : 'Key'}>
            <input type="password" autoComplete="off" className={FIELD} value={form.key} onChange={(e) => set({ key: e.target.value })} />
          </Labelled>
        )}
        {entry?.key_url && <KeyLink entry={entry} />}
        {entry?.name === 'zai' && <ZaiPlan cfg={cfg} apply={apply} />}
        <div className="flex gap-2">
          {picked && <button type="submit" className={PRIMARY} disabled={busy || !ready}>{busy ? 'Connecting' : 'Connect'}</button>}
          <button type="button" className={BUTTON} onClick={onClose}>Close</button>
        </div>
      </form>
    </div>
  )
}

export function Connections({ cfg, listings, busy, open, setOpen, saveConnection, checkConnection, apply }) {
  const names = Object.keys(cfg.providers || {}).sort()
  const connect = async (name, def) => { if (await saveConnection(name, def, true)) setOpen(null) }
  return (
    <Section title="Connections" intro="Where your models come from: servers on this computer, or online services you have a key for.">
      <div>
        {names.map((name) => {
          const state = connectionState(cfg, name, listings)
          return (
            <Row key={name} title={connectionName(cfg, name)} help={isLocal(cfg, name) ? 'On this computer' : 'Online'}
              below={open === name && (
                <Editor cfg={cfg} name={name} state={state} busy={busy} apply={apply} onSave={saveConnection}
                  onCheck={checkConnection}
                  onRemove={async (n) => { if (await saveConnection(n, null)) setOpen(null) }} />
              )}>
              <Status tone={state.tone}>{state.text}</Status>
              <button type="button" className={BUTTON} aria-expanded={open === name}
                aria-label={`${open === name ? 'Close' : 'Edit'} ${connectionName(cfg, name)}`}
                onClick={() => setOpen(open === name ? null : name)}>{open === name ? 'Close' : 'Edit'}</button>
            </Row>
          )
        })}
      </div>
      {open === '+add'
        ? <AddConnection cfg={cfg} busy={busy} apply={apply} onConnect={connect} onClose={() => setOpen(null)} />
        : <button type="button" className={BUTTON} onClick={() => setOpen('+add')}>Add a connection</button>}
    </Section>
  )
}
