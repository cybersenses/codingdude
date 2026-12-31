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
// The Settings screen's decisions, free of React: what to call a model, whether
// CodingDude is ready to run, which thinking levels to offer, and what changes
// along when the main model is swapped.

export interface Facts {
  name: string | null
  description: string | null
  context: number | null
  max_output: number | null
  images: boolean | null
  thinking: { choices: string[]; by_default: boolean } | null
}

/** One provider's entry from GET /config/provider-models. */
export interface Listing {
  configured: boolean
  ok: boolean | null
  status: number | null
  detail: string | null
  models: string[]
  details?: Record<string, Facts>
}
export type Listings = Record<string, Listing>

export interface RoleSetting { model?: string | null; thinking?: string | null }

export interface CatalogEntry {
  name: string; label: string; env_var: string | null; base_url: string | null
  needs_key: boolean; note: string; key_url?: string | null
}

/** The slice of GET /config/models the screen reads. */
export interface SettingsConfig {
  models: {
    main: string; subagent: string; fallback: string; vision: string | null
    [key: string]: unknown
  }
  functions?: Record<string, RoleSetting>
  providers?: Record<string, string | null>
  provider_defs?: Record<string, { base_url?: string; env_var?: string }>
  provider_catalog?: CatalogEntry[]
  coding_plan_url?: string
}

export type Patch = Record<string, unknown>

export function splitRef(ref: string): { provider: string; id: string } {
  const at = ref.indexOf(':')
  return at < 0 ? { provider: '', id: ref } : { provider: ref.slice(0, at), id: ref.slice(at + 1) }
}

const SPELLING: Record<string, string> = {
  deepseek: 'DeepSeek', glm: 'GLM', gpt: 'GPT', openai: 'OpenAI', llama: 'Llama',
}

/** A readable name for a model id that came without one. */
export function friendlyId(id: string): string {
  const last = id.replace(/^hf:/, '').split('/').pop() || id
  const words = last.replace(/\.gguf$/i, '').split(/[-_\s]+/).filter(Boolean)
  return words
    .map((w) => SPELLING[w.toLowerCase()] ?? w.charAt(0).toUpperCase() + w.slice(1))
    .join(' ') || id
}

export function factsFor(ref: string | null, listings: Listings | null): Facts | null {
  if (!ref) return null
  const { provider, id } = splitRef(ref)
  return listings?.[provider]?.details?.[id] ?? null
}

export function modelName(ref: string, listings: Listings | null): string {
  return factsFor(ref, listings)?.name || friendlyId(splitRef(ref).id)
}

export function connectionName(cfg: SettingsConfig, provider: string): string {
  const entry = cfg.provider_catalog?.find((e) => e.name === provider)
  return entry ? entry.label.replace(/ \(local\)$/, '') : friendlyId(provider)
}

export function isLocalUrl(url: string | null | undefined): boolean {
  try {
    return ['localhost', '127.0.0.1', '[::1]'].includes(new URL(url || '').hostname)
  } catch {
    return false
  }
}

export function connectionUrl(cfg: SettingsConfig, provider: string): string {
  return cfg.provider_defs?.[provider]?.base_url
    || cfg.provider_catalog?.find((e) => e.name === provider)?.base_url || ''
}

export function isLocal(cfg: SettingsConfig, provider: string): boolean {
  return isLocalUrl(connectionUrl(cfg, provider))
}

export interface State { tone: 'ok' | 'bad' | 'wait'; text: string }

/** One connection's state in a few words. */
export function connectionState(
  cfg: SettingsConfig, provider: string, listings: Listings | null,
): State {
  if (!listings) return { tone: 'wait', text: 'Checking' }
  const e = listings[provider]
  if (!e || !e.configured) return { tone: 'bad', text: 'Needs a key' }
  if (e.ok === null) return { tone: 'ok', text: 'Key saved' }
  if (e.ok) {
    const n = e.models.length
    return n === 0
      ? { tone: 'bad', text: 'Working, but has no models' }
      : { tone: 'ok', text: `Working, ${n} model${n === 1 ? '' : 's'}` }
  }
  if (e.status === 401 || e.status === 403) return { tone: 'bad', text: 'Key not accepted' }
  if (e.status) return { tone: 'bad', text: `Answered with an error (${e.status})` }
  return { tone: 'bad', text: isLocal(cfg, provider) ? 'Not running' : "Can't be reached" }
}

export interface Readiness extends State {
  ready: boolean
  /** What fixes it: open this connection, add one, or pick another model. */
  fix?: 'connection' | 'add' | 'model'
}

/** Can CodingDude answer a message right now, and if not, what is missing? */
export function readiness(cfg: SettingsConfig, listings: Listings | null): Readiness {
  const { provider, id } = splitRef(cfg.models.main)
  const name = modelName(cfg.models.main, listings)
  const where = connectionName(cfg, provider)
  if (!listings) return { ready: false, tone: 'wait', text: `Checking ${name}` }
  const usable = Object.values(listings).some((e) => e.configured)
  const e = listings[provider]
  if (!e || !e.configured) {
    return usable
      ? { ready: false, tone: 'bad', fix: 'model', text: `${name} needs a ${where} key. Choose a model you are connected to, or add the key.` }
      : { ready: false, tone: 'bad', fix: 'add', text: 'Connect a model to get started.' }
  }
  if (e.ok === false) {
    const state = connectionState(cfg, provider, listings)
    const text = state.text === 'Key not accepted' ? `${where} doesn't accept the saved key.`
      : state.text === 'Not running' ? `${where} isn't running. Start it, then check again.`
        : state.text === "Can't be reached" ? `${where} can't be reached. Check your internet connection.`
          : `${where} answered with an error (${e.status}).`
    return { ready: false, tone: 'bad', fix: 'connection', text }
  }
  const local = isLocal(cfg, provider)
  if (e.ok && local && !e.models.includes(id)) {
    return { ready: false, tone: 'bad', fix: 'model', text: `${where} doesn't have ${name} right now. Choose another model.` }
  }
  return {
    ready: true, tone: 'ok',
    text: `Ready. Your messages go to ${name}, ${local ? 'running on this computer' : `online through ${where}`}.`,
  }
}

// ---- thinking -------------------------------------------------------------

const LEVELS = ['minimal', 'low', 'medium', 'high', 'xhigh']
const LEVEL_NAMES: Record<string, string> = {
  off: 'Off', minimal: 'Very light', low: 'Light', medium: 'Medium', high: 'Deep', xhigh: 'Deepest',
}

const kept = (value: string, what: string): string | null =>
  value ? `${LEVEL_NAMES[value] ?? value} is saved. ${what}` : null

export interface ThinkingControl {
  options: Array<{ value: string; label: string }>
  /** The option in effect; '' is "Automatic". */
  selected: string
  /** One sentence about what this model offers. */
  note: string
  /** Set when the saved level is not one this model has: what happens instead. */
  adjusted: string | null
}

/** Which thinking options to show, and which one the stored value amounts to.
 *
 * A stored level the model lacks takes effect as the next stronger one it has,
 * or its strongest: the rule the runtime applies, so the screen shows what
 * really happens and the stored value survives a swap there and back. */
export function thinkingControl(
  facts: Facts | null, stored: string | null | undefined,
): ThinkingControl {
  const known = facts?.thinking ?? null
  const value = ['none', 'false', 'disabled'].includes(stored || '') ? 'off' : stored || ''
  const choices = known ? known.choices : ['off', ...LEVELS]
  const levels = choices.filter((c) => c !== 'off')
  if (levels.length === 0) {
    return {
      options: [], selected: '', note: 'This model answers straight away. It has no thinking step.',
      adjusted: kept(value, "This model doesn't think."),
    }
  }
  if (known && choices.length === 1) {
    return {
      options: [], selected: levels[0], note: 'This model always thinks before it answers.',
      adjusted: value && value !== levels[0] ? kept(value, 'This model always thinks.') : null,
    }
  }
  const onOff = known !== null && levels.length === 1
  const wanted = LEVELS.indexOf(value)
  const atLeast = levels.find((l) => LEVELS.indexOf(l) >= wanted) ?? levels[levels.length - 1]
  let selected = ''
  if (value === 'off') selected = choices.includes('off') ? 'off' : levels[0]
  else if (value) selected = atLeast
  else if (onOff) selected = known!.by_default ? levels[0] : 'off'
  const options = choices.map((c) => ({
    value: c, label: onOff && c !== 'off' ? 'On' : LEVEL_NAMES[c] ?? c,
  }))
  if (!onOff) options.unshift({ value: '', label: 'Automatic' })
  const effect = options.find((o) => o.value === selected)?.label ?? ''
  return {
    options, selected,
    adjusted: value && value !== selected ? kept(value, `This model uses ${effect} instead.`) : null,
    note: known === null
      ? "Slower, but better at hard problems. This model's provider doesn't say which levels it supports."
      : onOff
        ? 'Slower, but better at hard problems.'
        : choices.includes('off')
          ? 'More thinking is slower, but better at hard problems.'
          : "More thinking is slower, but better at hard problems. This model can't switch it off.",
  }
}

// ---- describing a model ---------------------------------------------------

/** Tokens as pages of text: about 0.75 words a token, 500 words a page. */
export function pagesOf(tokens: number): string {
  const pages = (tokens * 0.75) / 500
  const step = pages >= 100 ? 10 : 1
  return Math.max(1, Math.round(pages / step) * step).toLocaleString('en-US')
}

export function describe(facts: Facts | null): string {
  if (!facts) return ''
  const parts: string[] = []
  if (facts.context) parts.push(`Holds about ${pagesOf(facts.context)} pages of conversation and code at once.`)
  if (facts.images === true) parts.push('Can read images.')
  if (facts.images === false) parts.push("Can't read images.")
  return parts.join(' ')
}

// ---- changing models ------------------------------------------------------

const SLOTS = ['subagent', 'fallback', 'vision'] as const

/** The settings that change along when the main model does.
 *
 * Every job on the same model as main follows it, which is what "Same as your
 * model" means on the screen. So does a job whose connection cannot be used at
 * all (a fresh install names providers nobody has a key for). */
export function changeMain(
  cfg: SettingsConfig, next: string, listings: Listings | null,
): Patch {
  const old = cfg.models.main
  const unusable = (ref: string) => listings !== null && !listings[splitRef(ref).provider]?.configured
  const patch: Patch = { main: next }
  for (const slot of SLOTS) {
    const ref = cfg.models[slot]
    if (ref && ref !== next && (ref === old || unusable(ref))) patch[slot] = next
  }
  if (!cfg.models.vision && unusable(old) && factsFor(next, listings)?.images) patch.vision = next
  const functions = cfg.functions ?? {}
  if (Object.values(functions).some((f) => f.model && f.model === old)) {
    patch.functions = Object.fromEntries(Object.entries(functions).map(
      ([name, f]) => [name, cleanRole(f.model === old ? { ...f, model: next } : f)]))
  }
  return patch
}

function cleanRole(role: RoleSetting): RoleSetting {
  return Object.fromEntries(Object.entries(role).filter(([, v]) => v))
}

/** The whole `functions` map with one role changed: a save replaces the map. */
export function changeRole(cfg: SettingsConfig, name: string, change: RoleSetting): Patch {
  const all = Object.fromEntries(
    Object.entries(cfg.functions ?? {}).map(([n, f]) => [n, cleanRole(f)]))
  all[name] = cleanRole({ ...all[name], ...change })
  if (Object.keys(all[name]).length === 0) delete all[name]
  return { functions: all }
}

/** The patch that puts back what `patch` is about to change. */
export function undoOf(cfg: SettingsConfig, patch: Patch): Patch {
  return Object.fromEntries(Object.keys(patch).map((key) => [
    key,
    key === 'functions'
      ? Object.fromEntries(Object.entries(cfg.functions ?? {}).map(([n, f]) => [n, cleanRole(f)]))
      : cfg.models[key] ?? null,
  ]))
}

const JOB_NAMES: Record<string, string> = {
  main: 'your model', subagent: 'helpers', fallback: 'the backup', vision: 'images',
}

/** The functions work is handed to, in the order a task meets them. The names
 * and count are fixed in functions.py; one missing here still shows, by its
 * own name. */
export const FUNCTIONS: Record<string, { label: string; does: string }> = {
  architect: { label: 'Architect', does: 'Plans how the parts fit together' },
  designer: { label: 'Designer', does: 'Works out how something should behave' },
  coder: { label: 'Coder', does: 'Writes the code' },
  debugger: { label: 'Debugger', does: 'Tracks down what went wrong' },
  evaluator: { label: 'Reviewer', does: 'Checks finished work' },
  researcher: { label: 'Researcher', does: 'Looks things up' },
}
export const functionName = (name: string): string =>
  FUNCTIONS[name]?.label ?? friendlyId(name)

/** The model a function runs on: its own, else the helpers'. */
export const functionModel = (cfg: SettingsConfig, name: string): string =>
  cfg.functions?.[name]?.model || cfg.models.subagent

/** The jobs that would stop working without this connection, in words. */
export function jobsUsing(cfg: SettingsConfig, provider: string): string[] {
  const on = (ref: unknown) => typeof ref === 'string' && splitRef(ref).provider === provider
  const jobs = Object.keys(JOB_NAMES).filter((k) => on(cfg.models[k])).map((k) => JOB_NAMES[k])
  for (const [name, f] of Object.entries(cfg.functions ?? {})) {
    if (name !== 'main' && on(f.model)) jobs.push(`the ${functionName(name).toLowerCase()}`)
  }
  return jobs
}

/** The different models on this computer that the settings would run, by name.
 *
 * Two or more is worth a warning: they share one graphics card. */
export function localModels(cfg: SettingsConfig, listings: Listings | null): string[] {
  const { main, subagent, fallback, vision } = cfg.models
  const refs = [main, subagent, fallback, vision, ...Object.entries(cfg.functions ?? {})
    .filter(([name]) => name !== 'main').map(([, f]) => f.model)]
  const local = refs.filter((r): r is string => !!r && isLocal(cfg, splitRef(r).provider))
  return [...new Set(local)].map((r) => modelName(r, listings))
}

// ---- the model list -------------------------------------------------------

/** Ids that name something other than a chat model. Hidden until searched for. */
const NOT_CHAT = /embed|whisper|tts|dall-e|moderation|realtime|transcribe|rerank|image-|sora/i

export interface ModelRow { ref: string; name: string; facts: Facts | null }
export interface ModelGroup { provider: string; label: string; rows: ModelRow[] }

export function modelGroups(
  cfg: SettingsConfig, listings: Listings | null, query = '',
): ModelGroup[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean)
  return Object.entries(listings ?? {})
    .map(([provider, e]) => ({
      provider,
      label: connectionName(cfg, provider),
      rows: e.models
        .map((id) => {
          const ref = `${provider}:${id}`
          return { ref, name: modelName(ref, listings), facts: factsFor(ref, listings) }
        })
        .filter((r) => (words.length
          ? words.every((w) => `${r.name} ${r.ref}`.toLowerCase().includes(w))
          : !NOT_CHAT.test(r.ref)))
        .sort((a, b) => a.name.localeCompare(b.name)),
    }))
    .filter((g) => g.rows.length > 0)
    .sort((a, b) => Number(isLocal(cfg, b.provider)) - Number(isLocal(cfg, a.provider))
      || a.label.localeCompare(b.label))
}
