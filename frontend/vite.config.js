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
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { readFileSync } from 'node:fs'

import { gitSha, writeBuildStamp } from './buildStamp.js'

const pkg = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf-8'))

// #382: one stamp, two readers — the footer (baked in by `define`) and
// `/health` (the sidecar the build writes next to index.html).
const sha = gitSha()
const builtAt = new Date().toISOString()

export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    {
      name: 'codingdude-build-stamp',
      apply: 'build',
      writeBundle(options) {
        writeBuildStamp(options.dir ?? 'dist', { sha, builtAt })
      },
    },
  ],
  // Build-time constants so the running bundle identifies itself on screen.
  define: {
    __APP_VERSION__: JSON.stringify(pkg.version),
    __BUILD_TIME__: JSON.stringify(builtAt),
    __GIT_SHA__: JSON.stringify(sha),
  },
  server: {
    proxy: {
      // Dev mode: proxy API calls to the codingdude server.
      '/api': {
        target: 'http://127.0.0.1:8765',
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
})
