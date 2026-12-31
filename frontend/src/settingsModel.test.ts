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
import type { Facts, Listings, SettingsConfig } from './settingsModel'
import {
  changeMain, changeRole, connectionState, describe as describeFacts, friendlyId,
  jobsUsing, localModels, modelGroups, modelName, readiness, thinkingControl, undoOf,
} from './settingsModel'

const GEMMA = 'magnitude:hf:unsloth/gemma-4-12B-it-qat-UD-Q4_K_XL.gguf'
const BONSAI = 'magnitude:hf:prism-ml/Bonsai-27B.gguf'
const FLASH = 'deepseek:deepseek-flash'

const facts = (over: Partial<Facts> = {}): Facts => ({
  name: null, description: null, context: null, max_output: null, images: null, thinking: null, ...over,
})
const listings: Listings = {
  magnitude: {
    configured: true, ok: true, status: 200, detail: null,
    models: [GEMMA, BONSAI].map((r) => r.slice('magnitude:'.length)),
    details: {
      [GEMMA.slice(10)]: facts({
        name: 'Gemma 4 12B', context: 262144, images: true,
        thinking: { choices: ['off', 'high'], by_default: true },
      }),
      [BONSAI.slice(10)]: facts({ images: false }),
    },
  },
  deepseek: { configured: true, ok: true, status: 200, detail: null, models: ['deepseek-flash', 'text-embed-1'], details: {} },
}
const cfg: SettingsConfig = {
  models: { main: GEMMA, subagent: GEMMA, fallback: FLASH, vision: GEMMA },
  functions: { main: { thinking: 'medium' }, coder: { model: GEMMA, thinking: 'high' }, researcher: { model: FLASH } },
  providers: { magnitude: null, deepseek: 'set' },
  provider_defs: { magnitude: { base_url: 'http://127.0.0.1:10100/inference/v1' } },
  provider_catalog: [{ name: 'deepseek', label: 'DeepSeek', env_var: null, base_url: null, needs_key: true, note: '' }],
}

describe('names', () => {
  it('prefers the name the provider gives, else tidies the id', () => {
    expect(modelName(GEMMA, listings)).toBe('Gemma 4 12B')
    expect(modelName(FLASH, listings)).toBe('DeepSeek Flash')
    expect(friendlyId('hf:unsloth/gemma-4-12b-it-Q4_K_M.gguf')).toBe('Gemma 4 12b It Q4 K M')
  })
})

describe('readiness', () => {
  it('names the model and where it runs', () => {
    expect(readiness(cfg, listings)).toMatchObject({
      ready: true, text: 'Ready. Your messages go to Gemma 4 12B, running on this computer.',
    })
  })
  it('says what is wrong and what fixes it', () => {
    const down = { ...listings, magnitude: { ...listings.magnitude, ok: false, status: null, models: [], details: {} } }
    expect(readiness(cfg, down)).toMatchObject({ ready: false, fix: 'connection' })
    expect(readiness(cfg, down).text).toContain("isn't running")
    const gone = { ...listings, magnitude: { ...listings.magnitude, models: ['other'] } }
    expect(readiness(cfg, gone)).toMatchObject({ ready: false, fix: 'model' })
    expect(readiness(cfg, {})).toMatchObject({ ready: false, fix: 'add' })
    expect(readiness(cfg, { deepseek: listings.deepseek })).toMatchObject({ fix: 'model' })
    expect(readiness(cfg, null).tone).toBe('wait')
  })
})

describe('connectionState', () => {
  const state = (over: object) => connectionState(cfg, 'deepseek', { deepseek: { ...listings.deepseek, ...over } }).text
  it('puts each outcome in words', () => {
    expect(state({})).toBe('Working, 2 models')
    expect(state({ configured: false, ok: null })).toBe('Needs a key')
    expect(state({ ok: null })).toBe('Key saved')
    expect(state({ ok: false, status: 401 })).toBe('Key not accepted')
    expect(state({ ok: false, status: null })).toBe("Can't be reached")
  })
})

describe('thinkingControl', () => {
  const having = (choices: string[], by_default = true) => facts({ thinking: { choices, by_default } })
  const labels = (c: ReturnType<typeof thinkingControl>) => c.options.map((o) => o.label)

  it('is a plain switch for a model with one level', () => {
    const c = thinkingControl(having(['off', 'high']), 'medium')
    expect(labels(c)).toEqual(['Off', 'On'])
    expect(c.selected).toBe('high')
    expect(thinkingControl(having(['off', 'high']), null).selected).toBe('high')
    expect(thinkingControl(having(['off', 'high'], false), null).selected).toBe('off')
    expect(thinkingControl(having(['off', 'high']), 'none').selected).toBe('off')
  })
  it('shows the level a stored value really amounts to', () => {
    const levels = having(['low', 'medium', 'xhigh'])
    expect(labels(thinkingControl(levels, null))).toEqual(['Automatic', 'Light', 'Medium', 'Deepest'])
    expect(thinkingControl(levels, null).selected).toBe('')
    expect(thinkingControl(levels, 'high').selected).toBe('xhigh')
    expect(thinkingControl(levels, 'off').selected).toBe('low')
    expect(thinkingControl(having(['off', 'low', 'medium']), 'xhigh').selected).toBe('medium')
  })
  it('says so when the saved level is not one the model has, and keeps quiet when it is', () => {
    expect(thinkingControl(having(['off', 'high']), 'medium').adjusted)
      .toBe('Medium is saved. This model uses On instead.')
    expect(thinkingControl(having([]), 'high').adjusted).toBe("Deep is saved. This model doesn't think.")
    expect(thinkingControl(having(['low', 'high']), 'high').adjusted).toBeNull()
    expect(thinkingControl(having(['off', 'high']), null).adjusted).toBeNull()
  })
  it('offers nothing where there is nothing to choose', () => {
    expect(thinkingControl(having([]), 'high').options).toEqual([])
    expect(thinkingControl(having(['high']), 'off').options).toEqual([])
  })
  it('offers every level when the provider says nothing', () => {
    expect(thinkingControl(facts(), 'low').options).toHaveLength(7)
  })
})

describe('changeMain', () => {
  it('takes every job on the same model along and leaves the others', () => {
    expect(changeMain(cfg, BONSAI, listings)).toEqual({
      main: BONSAI, subagent: BONSAI, vision: BONSAI,
      functions: { main: { thinking: 'medium' }, coder: { model: BONSAI, thinking: 'high' }, researcher: { model: FLASH } },
    })
  })
  it('keeps every function\'s own thinking level, whatever the new model offers', () => {
    const functions = {
      main: { thinking: 'medium' }, coder: { model: GEMMA, thinking: 'xhigh' },
      evaluator: { model: GEMMA, thinking: 'minimal' }, researcher: { thinking: 'low' },
    }
    const patch = changeMain({ ...cfg, functions }, BONSAI, listings)
    expect(patch.functions).toEqual({
      main: { thinking: 'medium' }, coder: { model: BONSAI, thinking: 'xhigh' },
      evaluator: { model: BONSAI, thinking: 'minimal' }, researcher: { thinking: 'low' },
    })
  })
  it('moves jobs off providers nobody has a key for', () => {
    const fresh: SettingsConfig = {
      models: { main: 'openai:a', subagent: 'openai:b', fallback: 'zai:c', vision: null }, functions: {},
    }
    expect(changeMain(fresh, GEMMA, listings)).toEqual({
      main: GEMMA, subagent: GEMMA, fallback: GEMMA, vision: GEMMA,
    })
  })
  it('is reversed by undoOf', () => {
    expect(undoOf(cfg, changeMain(cfg, BONSAI, listings))).toEqual({
      main: GEMMA, subagent: GEMMA, vision: GEMMA, functions: cfg.functions,
    })
    expect(undoOf(cfg, { max_tokens: 5 })).toEqual({ max_tokens: null })
  })
})

describe('changeRole', () => {
  it('sends the whole map and drops a role left empty', () => {
    expect(changeRole(cfg, 'researcher', { model: null })).toEqual({
      functions: { main: { thinking: 'medium' }, coder: { model: GEMMA, thinking: 'high' } },
    })
  })
})

describe('lists and descriptions', () => {
  it('groups by connection, local first, and hides non-chat models until searched', () => {
    const groups = modelGroups(cfg, listings)
    expect(groups.map((g) => g.label)).toEqual(['Magnitude', 'DeepSeek'])
    expect(groups[1].rows.map((r) => r.ref)).toEqual([FLASH])
    expect(modelGroups(cfg, listings, 'embed')[0].rows).toHaveLength(1)
  })
  it('puts a window in pages', () => {
    expect(describeFacts(listings.magnitude.details![GEMMA.slice(10)]))
      .toBe('Holds about 390 pages of conversation and code at once. Can read images.')
    expect(describeFacts(null)).toBe('')
  })
  it('counts the different models that would share this computer', () => {
    expect(localModels(cfg, listings)).toEqual(['Gemma 4 12B'])
    const two = { ...cfg, functions: { coder: { model: BONSAI }, main: { model: 'magnitude:unused' } } }
    expect(localModels(two, listings)).toEqual(['Gemma 4 12B', 'Bonsai 27B'])
  })
  it('names what a connection is used for', () => {
    expect(jobsUsing(cfg, 'deepseek')).toEqual(['the backup', 'the researcher'])
  })
})
