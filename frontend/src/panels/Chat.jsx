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
import React, { useEffect, useRef } from 'react'
import ReactMarkdown from 'react-markdown'
import { CD_OPEN_SCHEME, parseCitationHref, rehypeCitations } from '../citations'
import {
  ApprovalCard, AskUserCard, EditBlock, PlanCard, ToolTimeline,
} from '../cards/chatCards.jsx'

// R69 #261: citations (path:line) become cdopen:// links via the rehype
// plugin; this renderer turns them into reveal buttons riding the same
// `cd-open-file` event the reveal_code tool uses. Real URLs render normally.
function CiteLink({ href, children }) {
  if (href && href.startsWith(CD_OPEN_SCHEME)) {
    const target = parseCitationHref(href)
    return (
      <button
        type="button"
        className="rounded bg-neutral-900 px-1 font-mono text-brand-300 hover:bg-brand-800 hover:text-brand-fg"
        title={target ? `open ${target.path}:${target.start}` : 'broken citation'}
        disabled={!target}
        onClick={() => target && window.dispatchEvent(new CustomEvent('cd-open-file', { detail: target }))}
      >{children}</button>
    )
  }
  return <a href={href} target="_blank" rel="noreferrer">{children}</a>
}

// R59 P0: moved verbatim out of App.jsx. Becomes the `chat` panel in P1; the
// prompt row is a separate panel (Prompt.jsx).
export function Chat({ messages, queued = [], waiting = false, streaming, onStop, onDecide, sessionId, suggestMode, onEditRevert, runId, changedNothing, loadProblems = [], takeovers = [], copy = null }) {
  // R67 #254: stick-to-bottom autoscroll. The old bottomRef.scrollIntoView()
  // fired on EVERY messages change - i.e. on every streaming delta - and
  // yanked the scroller to the bottom no matter where the user had scrolled
  // to read, pinning them to the tail of the conversation ("every activity
  // forces it up again"). scrollIntoView also walks ALL scrollable ancestors,
  // so it must never be used here. Instead: scroll the chat's own scroller,
  // and only while the user is at (or within 24px of) the bottom. Scrolling
  // up to read disarms it; scrolling back to the bottom re-arms it. Sending
  // your own message always re-arms it (the last message is then yours).
  const scrollRef = useRef(null)
  const stickRef = useRef(true)
  useEffect(() => { stickRef.current = true }, [sessionId])
  const onScroll = () => {
    const el = scrollRef.current
    if (el) stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24
  }
  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const userJustSent = messages.length > 0 && messages[messages.length - 1].role === 'user'
    if (stickRef.current || userJustSent) el.scrollTop = el.scrollHeight
  }, [messages, queued])
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {copy && (
        <div role="note" className="border-b border-line bg-accent/10 px-4 py-1.5 text-xs text-ink-muted">
          Another session was working in this project, so this one has its own copy, starting from your
          last commit: <code className="break-all">{copy.path}</code>. To bring its work back, ask for
          branch <code className="break-all">{copy.branch}</code> to be committed and merged.
        </div>
      )}
      <div ref={scrollRef} onScroll={onScroll} className="flex-1 space-y-3 overflow-y-auto p-4">
        {messages.map((m, i) => (
          <div key={i} className={m.role === 'user' ? 'text-right' : ''}>
            <div
              className={`inline-block max-w-[85%] whitespace-pre-wrap break-words [&_pre]:overflow-x-auto rounded-lg px-3 py-2 text-base ${
                m.role === 'user' ? 'bg-brand-700 text-brand-fg' : 'bg-neutral-800 text-neutral-200'
              }`}
            >
              {m.role === 'user'
                ? m.text
                : (
                  <ReactMarkdown rehypePlugins={[rehypeCitations]} components={{ a: CiteLink }}>
                    {m.text}
                  </ReactMarkdown>
                )}
              {m.streaming && <span className="animate-pulse">▍</span>}
            </div>
            {m.toolEvents && <ToolTimeline events={m.toolEvents} />}
            {m.review && (
              <div className="my-1 rounded border border-accent/50 bg-accent/15 p-2 text-xs">
                <div className="font-semibold text-accent">Reviewer findings</div>
                <pre className="whitespace-pre-wrap text-neutral-300">{m.review}</pre>
              </div>
            )}
            {m.edits && suggestMode && m.edits.map((ed, ei) => (
              <EditBlock key={ei} edit={ed} sessionId={sessionId}
                onRevert={() => onEditRevert(i, ed)} />
            ))}
            {m.ask && runId && (
              <AskUserCard key={m.ask.id} ask={m.ask} runId={runId} />
            )}
            {m.gate && !m.gate.startsWith('plan:') && <ApprovalCard command={m.gate} onDecide={onDecide} />}
            {m.gate && m.gate.startsWith('plan:') && sessionId && (
              <>
                <PlanCard sessionId={sessionId} onDecide={onDecide} />
                <div className="my-1 flex gap-2">
                  <button className="rounded bg-brand-700 px-3 py-1 text-xs text-brand-fg hover:bg-brand-600"
                    onClick={() => onDecide('approve')}>Approve plan</button>
                  <button className="rounded bg-danger px-3 py-1 text-xs text-danger-fg hover:bg-danger/90"
                    onClick={() => onDecide('deny')}>Reject</button>
                </div>
              </>
            )}
          </div>
        ))}
        {queued.map((q) => (
          <div key={q.id} className="text-right">
            <div className="inline-block max-w-[85%] whitespace-pre-wrap break-words rounded-lg border border-dashed border-line px-3 py-2 text-base text-ink">
              {q.text}
            </div>
            <div role="status" className="text-xs text-ink-muted">
              {q.nextRun || !streaming ? 'Starts when this run has ended.'
                : waiting ? 'Waiting. This does not answer the question above; the agent reads it after that.'
                  : 'Waiting. The agent reads this at its next step.'}
            </div>
          </div>
        ))}
        {takeovers.map((line) => (
          <div key={line} role="status" className="text-xs text-warning">{line}</div>
        ))}
        {changedNothing && !streaming && (
          <div className="text-xs text-ink-muted">This run changed no files.</div>
        )}
        {loadProblems.length > 0 && !streaming && (
          <div role="alert" className="rounded border border-danger/60 px-2 py-1 text-xs text-danger">
            This work is not finished: after it, these files no longer load.
            <ul className="mt-1 list-disc pl-4 font-mono">
              {loadProblems.map((problem) => <li key={problem} className="break-words">{problem}</li>)}
            </ul>
          </div>
        )}
        {streaming && (
          <button
            className="rounded border border-danger/60 px-2 py-1 text-xs text-danger hover:bg-danger/20"
            onClick={onStop}
          >
            ■ Stop
          </button>
        )}
      </div>
    </div>
  )
}
