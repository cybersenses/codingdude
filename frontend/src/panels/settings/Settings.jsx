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
import React, { useCallback, useEffect, useRef, useState } from 'react'
import { call } from '../../api'
import {
  changeMain, changeRole, connectionName, describe, factsFor, FUNCTIONS, functionModel,
  functionName, isLocal, localModels, modelName, readiness, splitRef, thinkingControl, undoOf,
} from '../../settingsModel'
import { Connections } from './Connections.jsx'
import { ModelDetails, ModelList, useModelChoice } from './ModelChoice.jsx'
import { BUTTON, Choices, NumberSetting, Row, Section, Status } from './parts.jsx'

/** Tells the app the saved settings changed, so the chat's model menu follows. */
export const SETTINGS_CHANGED = 'cd-settings-changed'

const errorText = (err) => String(err instanceof Error ? err.message : err)

function Thinking({ label, facts, stored, onPick }) {
  const c = thinkingControl(facts, stored)
  return c.options.length > 0
    ? <Choices label={label} options={c.options} selected={c.selected} onPick={(v) => onPick(v || null)} />
    : <span className="text-[13px] text-ink-muted">{c.selected ? 'Always on' : 'No thinking'}</span>
}

function JobRow({ title, help, warning, ...choice }) {
  const { button, list } = useModelChoice({ label: title, ...choice })
  return (
    <Row title={title} help={help} below={<>
      {warning && <p className="mt-1 text-xs text-warning">{warning}</p>}
      {list}
    </>}>{button}</Row>
  )
}

function FunctionRow({ cfg, listings, name, does, apply, refresh }) {
  const own = cfg.functions?.[name] || {}
  const model = functionModel(cfg, name)
  const { main, subagent } = cfg.models
  const extras = [{ label: 'Same as your model', value: main, on: model === main }]
  if (subagent !== main) extras.push({ label: 'Same as helpers', value: null, on: !own.model })
  const title = functionName(name)
  const { button, list } = useModelChoice({
    cfg, listings, value: model, extras, label: `${title} model`, onOpen: refresh,
    onPick: (v) => apply(
      changeRole(cfg, name, { model: v }), `${title} model changed.`),
  })
  const adjusted = thinkingControl(factsFor(model, listings), own.thinking).adjusted
  return (
    <div className="border-t border-line py-2.5" data-function={name}>
      <div className="text-[13px] text-ink">{title}</div>
      <div className="mb-2 text-xs text-ink-muted">{does}</div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        {button}
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-ink-muted">Thinking</span>
          <Thinking label={`${title} thinking`} facts={factsFor(model, listings)} stored={own.thinking}
            onPick={(v) => apply(changeRole(cfg, name, { thinking: v }), `${title} thinking changed.`)} />
        </div>
      </div>
      {listings && adjusted && <p className="mt-1.5 text-xs text-ink-muted">{adjusted}</p>}
      {list}
    </div>
  )
}

function Expert({ cfg, apply }) {
  const { models } = cfg
  const save = (key, what) => (v) => apply({ [key]: v }, `${what} saved.`)
  const windowKey = models.main
  const windows = models.context_limits || {}
  return (
    <details className="border-t border-line pt-3">
      <summary className="cursor-pointer text-[15px] font-semibold text-ink">Expert settings</summary>
      <p className="mb-2 mt-1 text-xs text-ink-muted">You can leave all of these empty. CodingDude reads the right values from your model.</p>
      <Row title="Spending limit per task" help="In US dollars. A task stops before it goes over. Only works for models with a known price.">
        <NumberSetting label="Spending limit per task" integer={false} value={models.max_cost_usd} placeholder="No limit" onSave={save('max_cost_usd', 'Spending limit')} />
      </Row>
      <Row title="Token limit per task" help="A token is about three quarters of a word. Works for every model.">
        <NumberSetting label="Token limit per task" value={models.max_total_tokens} placeholder="No limit" onSave={save('max_total_tokens', 'Token limit')} />
      </Row>
      <Row title="Steps per task" help="How many times the model may be asked before the task stops.">
        <NumberSetting label="Steps per task" value={models.request_limit} placeholder="500"
          onSave={(v) => apply({ request_limit: v ?? 500 }, 'Steps per task saved.')} />
      </Row>
      <Row title="Longest answer" help="In tokens. Never more than the model itself allows.">
        <NumberSetting label="Longest answer" value={models.max_tokens} placeholder="Automatic" onSave={save('max_tokens', 'Longest answer')} />
      </Row>
      <Row title="Memory for your model" help="In tokens. Set it only to use less than the model offers.">
        <NumberSetting key={windowKey} label="Memory for your model" value={windows[windowKey]} placeholder="Automatic" onSave={(v) => {
          const next = { ...windows, [windowKey]: v }
          if (v === null) delete next[windowKey]
          apply({ context_limits: Object.keys(next).length ? next : null }, 'Memory saved.')
        }} />
      </Row>
      {models.context_limit != null && (
        <Row title="Older memory setting" help="Used only for a model that doesn't report its own memory.">
          <NumberSetting label="Older memory setting" value={models.context_limit} placeholder="Off" onSave={save('context_limit', 'Older memory setting')} />
        </Row>
      )}
      <p className="border-t border-line pt-2.5 text-xs text-ink-muted">Everything here is stored in config.toml, in the .codingdude folder of your user account.</p>
    </details>
  )
}

export function Settings({ cfg, setCfg, chatModel, clearChatModel }) {
  const [listings, setListings] = useState(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState(null) // {ok, text, undo?}
  const [openConnection, setOpenConnection] = useState(null)
  const [choosing, setChoosing] = useState(false)
  const connectionsRef = useRef(null)
  const latest = useRef(cfg)
  latest.current = cfg

  const refresh = useCallback(async () => {
    try {
      const r = await call('/config/provider-models')
      setListings(r.providers)
      return r.providers
    } catch (err) {
      setNotice({ ok: false, text: `Couldn't load your models. ${errorText(err)}` })
      return null
    }
  }, [])
  useEffect(() => { refresh() }, [refresh])

  const put = async (body) => {
    const r = await call('/config/models', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    })
    setCfg(r.effective)
    window.dispatchEvent(new Event(SETTINGS_CHANGED))
  }

  // Every choice saves itself. Only the changed fields travel, and what they
  // replace is kept for Undo.
  const apply = async (patch, text) => {
    const undo = undoOf(latest.current, patch)
    try {
      await put({ models: patch })
      setNotice({ ok: true, text: `${text} Used from your next message.`, undo })
      if ('context_limits' in patch || 'fallback_base_url' in patch) refresh()
    } catch (err) {
      setNotice({ ok: false, text: `Not saved. ${errorText(err)}` })
    }
  }
  const undo = async () => {
    const patch = notice.undo
    try {
      await put({ models: patch })
      setNotice({ ok: true, text: 'Put back.' })
      if ('context_limits' in patch || 'fallback_base_url' in patch) refresh()
    } catch (err) {
      setNotice({ ok: false, text: `Not put back. ${errorText(err)}` })
    }
  }

  // Asks the service itself whether the key works: some list their models to
  // anyone, so a list alone proves nothing.
  const check = async (name) => {
    const [checked, found] = await Promise.all([
      call(`/config/verify?provider=${encodeURIComponent(name)}`), refresh(),
    ])
    const result = checked.providers[name]
    if (found && result && result.ok === false && result.configured) {
      setListings({ ...found, [name]: { ...found[name], ok: false, status: result.status } })
    }
    return result
  }
  const checkConnection = async (name) => {
    setBusy(true)
    try { await check(name); setNotice(null) } catch (err) {
      setNotice({ ok: false, text: `Couldn't check. ${errorText(err)}` })
    } finally { setBusy(false) }
  }
  const saveConnection = async (name, def, added = false) => {
    setBusy(true)
    const label = connectionName(cfg, name)
    try {
      await put({ providers: { [name]: def } })
      if (def === null) {
        await refresh()
        setNotice({ ok: true, text: `${label} removed.` })
        return true
      }
      const result = await check(name)
      if (result?.ok === false) {
        setNotice({
          ok: false,
          text: result.status === 401 || result.status === 403
            ? `${label} is saved, but it doesn't accept this key. Check that you copied all of it.`
            : `${label} is saved, but it isn't answering.`,
        })
        if (added) setOpenConnection(name)
        return !added
      }
      setNotice({ ok: true, text: `${label} ${added ? 'connected' : 'saved'}.` })
      if (added && !readiness(latest.current, listings).ready) setChoosing(true)
      return true
    } catch (err) {
      setNotice({ ok: false, text: `Not saved. ${errorText(err)}` })
      return false
    } finally { setBusy(false) }
  }

  const { main, subagent, fallback, vision } = cfg.models
  const facts = factsFor(main, listings)
  const status = readiness(cfg, listings)
  const provider = splitRef(main).provider
  const thinking = thinkingControl(facts, cfg.functions?.main?.thinking)
  const same = (value) => ({ label: 'Same as your model', value: main, on: value === main })
  const fix = () => {
    if (status.fix === 'model') { setChoosing(true); return }
    setOpenConnection(status.fix === 'add' ? '+add' : provider)
    connectionsRef.current?.scrollIntoView({ block: 'start' })
  }
  const overridden = chatModel && chatModel !== main
  const specs = (cfg.function_specs || []).map((s) => s.name).filter((n) => n !== 'main')
  const order = Object.keys(FUNCTIONS)
  specs.sort((a, b) => (order.indexOf(a) + 1 || 99) - (order.indexOf(b) + 1 || 99))
  const locals = localModels(cfg, listings)
  const visionBlind = vision && factsFor(vision, listings)?.images === false

  return (
    <div className="mx-auto max-w-[46rem] space-y-6 px-3 pb-10 pt-3 text-ink">
      <header className="space-y-1.5">
        <h1 className="text-lg font-semibold">Settings</h1>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <Status tone={status.tone}>{status.text}</Status>
          {status.fix && (
            <button type="button" className={BUTTON} onClick={fix}>
              {{ model: 'Choose a model', add: 'Add a connection', connection: 'Open connection' }[status.fix]}
            </button>
          )}
        </div>
        {overridden && (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-[13px] text-warning">
            <span>The chat box is set to {modelName(chatModel, listings)}, so your messages go there instead.</span>
            <button type="button" className={BUTTON} onClick={clearChatModel}>Use {modelName(main, listings)}</button>
          </div>
        )}
      </header>

      <div aria-live="polite" className={notice ? 'sticky top-0 z-10' : ''}>
        {notice && (
          <div className={`flex items-center gap-3 rounded border bg-surface px-3 py-2 text-[13px] ${notice.ok ? 'border-success' : 'border-danger'}`}>
            <span className="flex-1">{notice.text}</span>
            {notice.undo && <button type="button" className="text-accent hover:underline" onClick={undo}>Undo</button>}
            <button type="button" aria-label="Dismiss" className="text-ink-muted hover:text-ink" onClick={() => setNotice(null)}>✕</button>
          </div>
        )}
      </div>

      <Section title="Your model">
        <div className="rounded-md border border-brand-400 bg-neutral-800 px-3.5 py-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="min-w-0">
              <div className="text-base font-semibold">{modelName(main, listings)}</div>
              <div className="text-xs text-ink-muted">
                {isLocal(cfg, provider) ? `On this computer, through ${connectionName(cfg, provider)}` : `Online, through ${connectionName(cfg, provider)}`}
              </div>
            </div>
            <button type="button" className={BUTTON} aria-expanded={choosing}
              onClick={() => { if (!choosing) refresh(); setChoosing(!choosing) }}>{choosing ? 'Close' : 'Change'}</button>
          </div>
          {choosing && (
            <ModelList cfg={cfg} listings={listings} value={main} onClose={() => setChoosing(false)}
              onPick={(ref) => {
                setChoosing(false)
                if (ref !== main) apply(changeMain(cfg, ref, listings), `Your model is now ${modelName(ref, listings)}.`)
              }} />
          )}
        </div>
        <div className="space-y-1">
          {describe(facts) && <p className="text-xs text-ink-muted">{describe(facts)}</p>}
          <ModelDetails model={main} listings={listings} />
        </div>
        <Row title="Thinking in your chats" help={listings ? thinking.note : null}
          below={listings && thinking.adjusted && <p className="mt-1 text-xs text-ink-muted">{thinking.adjusted}</p>}>
          <Thinking label="Thinking in your chats" facts={facts} stored={cfg.functions?.main?.thinking}
            onPick={(v) => apply(changeRole(cfg, 'main', { thinking: v }), 'Thinking changed.')} />
        </Row>
      </Section>

      <Section title="Functions" intro="Your model hands parts of a task to these. Give each one its own model and thinking level: a stronger model for planning and a cheaper one for bulk work keeps costs down. Thinking levels stay saved when you change models.">
        {locals.length > 1 && (
          <p className="rounded border border-warning px-3 py-2 text-xs text-warning">
            You use {locals.length} models on this computer: {locals.join(', ')}. Unless your graphics card has room
            for all of them at once, the server has to swap them, which is slow, or one fails to load. One model
            on this computer plus online models avoids that.
          </p>
        )}
        <div>
          {specs.map((name) => (
            <FunctionRow key={name} cfg={cfg} listings={listings} name={name} does={FUNCTIONS[name]?.does}
              apply={apply} refresh={refresh} />
          ))}
        </div>
      </Section>

      <Section title="Other jobs">
        <div>
          <JobRow title="Helpers" help="Side tasks that don't belong to one of the functions above" cfg={cfg} listings={listings}
            value={subagent} extras={[same(subagent)]} onOpen={refresh}
            onPick={(v) => apply({ subagent: v }, 'Helpers changed.')} />
          <JobRow title="Backup" help="Takes over for any job whose model stops answering. The chat says when" cfg={cfg} listings={listings} value={fallback}
            extras={[{ label: 'No backup', value: main, on: fallback === main }]} onOpen={refresh}
            onPick={(v) => apply({ fallback: v }, 'Backup changed.')} />
          <JobRow title="Images" help="Looks at pictures you attach" cfg={cfg} listings={listings} value={vision} needImages
            warning={visionBlind ? `${modelName(vision, listings)} can't read images. Choose one that can, or turn this off.` : null}
            extras={[same(vision), { label: 'Off', value: null, on: !vision }]} onOpen={refresh}
            onPick={(v) => apply({ vision: v }, 'Images changed.')} />
        </div>
      </Section>

      <div ref={connectionsRef}>
        <Connections cfg={cfg} listings={listings} busy={busy} open={openConnection} setOpen={setOpenConnection}
          saveConnection={saveConnection} checkConnection={checkConnection} apply={apply} />
      </div>

      <Expert cfg={cfg} apply={apply} />
    </div>
  )
}
