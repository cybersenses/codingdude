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
// #364: the build stamp must not claim more than it knows.
//
// `git rev-parse --short HEAD` reports the last commit, not the source that
// was compiled: a bundle built while the working tree held uncommitted code
// still called itself a clean build of that commit, and the footer then
// presented that label as if it identified the running code. The `-dirty`
// suffix is what makes those two states distinguishable on screen.
//
// The failure path stamps 'unknown' rather than an empty string: a blank
// footer segment reads as "no information", which is not what "git was
// unavailable" means.
//
// #382: the probe is scoped to the bundle's own inputs, and the stamp is also
// written to a sidecar the server can read, so `<sha>` identifies the commit
// whose UI sources produced this bundle and a bundle that predates the running
// commit is detectable rather than silently presented as current.

import { execSync } from 'node:child_process'
import { mkdirSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/**
 * What actually feeds the bundle: the compiled sources, the copied `public`
 * directory, the HTML entry Vite rewrites, and the configs read at build time.
 *
 * `git status --porcelain` with no pathspec answers "is the repo clean?", which
 * is not what `-dirty` claims: an unrelated edit (ROADMAP bookkeeping, a Python
 * test) stamped a byte-identical UI build `<sha>-dirty`.
 */
export const BUNDLE_INPUT_PATHS = Object.freeze([
  'src',
  'public',
  'index.html',
  'vite.config.js',
  'buildStamp.js',
  'package.json',
  'package-lock.json',
  'tsconfig.json',
])

/**
 * Pathspecs are relative to git's cwd, and the build may be started from the
 * repo root or from `frontend/`; pinning the cwd makes the list unambiguous.
 */
const FRONTEND_DIR = dirname(fileURLToPath(import.meta.url))

const GIT_OPTS = { stdio: ['ignore', 'pipe', 'ignore'], cwd: FRONTEND_DIR }

/**
 * @param {(cmd: string, opts?: object) => Buffer|string} exec injected for
 *   tests; defaults to child_process.execSync.
 * @returns {string} `<sha>`, `<sha>-dirty`, or `unknown`.
 */
export function gitSha(exec = execSync) {
  try {
    const sha = exec('git rev-parse --short HEAD', GIT_OPTS).toString().trim()
    if (!sha) {
      console.warn('[build] git rev-parse returned nothing — stamping "unknown"')
      return 'unknown'
    }
    const dirty = exec(
      `git status --porcelain -- ${BUNDLE_INPUT_PATHS.join(' ')}`,
      GIT_OPTS,
    ).toString().trim()
    return dirty ? `${sha}-dirty` : sha
  } catch (error) {
    console.warn(`[build] git unavailable (${error.message}) — stamping "unknown"`)
    return 'unknown'
  }
}

/**
 * #382: Vite inlines `__GIT_SHA__` into hashed JS, where the server cannot
 * find it, and `frontend/dist` is gitignored and built on demand — so the
 * served bundle's stamp can name an old commit indefinitely. This sidecar
 * carries the very same value next to `index.html`, in a file `/health` can
 * read, which is what turns that staleness into an observable field.
 *
 * @param {string} outDir the directory Vite wrote the bundle to.
 * @param {{sha: string, builtAt: string}} stamp the values already baked in.
 */
export function writeBuildStamp(outDir, { sha, builtAt }) {
  mkdirSync(outDir, { recursive: true })
  writeFileSync(
    join(outDir, 'build-stamp.json'),
    JSON.stringify({ sha, built_at: builtAt }, null, 2) + '\n',
    'utf-8',
  )
}
