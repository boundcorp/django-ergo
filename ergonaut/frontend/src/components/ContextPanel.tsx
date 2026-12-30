import { useState } from 'react'
import type { Call, Compaction, TurnContext } from '../api'
import { api } from '../api'
import Markdown from './Markdown'

export function ContextPanel({ call }: { call: Call }) {
  const [open, setOpen] = useState(false)
  const [context, setContext] = useState<TurnContext | null>(null)
  const [error, setError] = useState('')
  if (!call.context) return null
  async function toggle() {
    setOpen(!open)
    if (!open && !context) {
      try {
        setContext(await api.callContext(call.id))
      } catch (e) {
        setError(String(e))
      }
    }
  }
  return (
    <div className="mt-2 text-xs text-muted">
      <button className="hover:text-ink" onClick={toggle} aria-expanded={open}>
        Context
      </button>
      {open && (
        <div className="mt-2 rounded-card border border-stroke bg-surface p-3 text-ink">
          {error ||
            (!context
              ? 'Loading…'
              : (() => {
                  const sections = Array.isArray(context.sections) ? context.sections : []
                  const activeSkills = Array.isArray(context.active_skills)
                    ? context.active_skills.filter((s): s is string => typeof s === 'string')
                    : null
                  const promptTokens = typeof context.prompt_tokens === 'number' ? context.prompt_tokens : 0
                  return (
                    <>
                      {typeof context.request_tokens === 'number' && context.request_tokens > 0 ? (
                        <>
                          <p>
                            {context.request_tokens.toLocaleString()} prompt tokens (largest request)
                            {typeof context.context_window === 'number' && (
                              <> / {context.context_window.toLocaleString()} window</>
                            )}
                          </p>
                          <p className="mt-1 text-muted">
                            Turn total: {promptTokens.toLocaleString()}
                            {typeof context.requests === 'number' && (
                              <>
                                {' '}
                                over {context.requests} {context.requests === 1 ? 'request' : 'requests'}
                              </>
                            )}
                          </p>
                        </>
                      ) : (
                        <p>{promptTokens.toLocaleString()} prompt tokens (turn total)</p>
                      )}
                      {typeof context.estimated_tokens === 'number' && (
                        <p className="mt-1 text-muted">
                          Estimated: {context.estimated_tokens.toLocaleString()} · Compact at:{' '}
                          {typeof context.compact_at_tokens === 'number'
                            ? context.compact_at_tokens.toLocaleString()
                            : 'off'}
                        </p>
                      )}
                      {context.native_messages != null &&
                        typeof context.native_messages === 'object' &&
                        typeof context.native_messages.count === 'number' && (
                          <p className="mt-1">
                            {context.native_messages.count} native messages (oldest #
                            {typeof context.native_messages.first_sequence === 'number'
                              ? context.native_messages.first_sequence
                              : '—'}
                            )
                            {typeof context.stubbed_results === 'number' && (
                              <> · {context.stubbed_results} tool results stubbed</>
                            )}
                          </p>
                        )}
                      {(typeof context.tool_count === 'number' ||
                        typeof context.prompt_chars === 'number' ||
                        activeSkills != null) && (
                        <p className="mt-1 text-muted">
                          {[
                            typeof context.tool_count === 'number' ? `${context.tool_count} tools` : null,
                            typeof context.prompt_chars === 'number'
                              ? `${context.prompt_chars.toLocaleString()} prompt chars`
                              : null,
                            activeSkills != null
                              ? `Skills: ${activeSkills.length > 0 ? activeSkills.join(', ') : 'none'}`
                              : null,
                          ]
                            .filter(Boolean)
                            .join(' · ')}
                        </p>
                      )}
                      {sections.map((section, i) => {
                        if (!section || typeof section !== 'object') return null
                        const title = typeof section.title === 'string' ? section.title : ''
                        const tokens = typeof section.tokens === 'number' ? section.tokens.toLocaleString() : '0'
                        const complete = section.complete ?? true
                        return (
                          <details key={i} className="mt-2">
                            <summary className="cursor-pointer">
                              {title} · {tokens} tokens{complete ? '' : ' · truncated'}
                            </summary>
                            {typeof section.text === 'string' && section.text ? (
                              <pre className="mt-1 whitespace-pre-wrap break-words">{section.text}</pre>
                            ) : null}
                          </details>
                        )
                      })}
                      {context.compaction && typeof context.compaction === 'object' && (
                        <details className="mt-2">
                          <summary className="cursor-pointer">
                            Compaction through #
                            {typeof context.compaction.upto_sequence === 'number'
                              ? context.compaction.upto_sequence
                              : '—'}{' '}
                            ·{' '}
                            {typeof context.compaction.message_count === 'number'
                              ? context.compaction.message_count
                              : 0}{' '}
                            messages
                          </summary>
                          <p className="my-1 text-muted">
                            {[context.compaction.reason, context.compaction.created_at]
                              .filter((value): value is string => typeof value === 'string' && value !== '')
                              .join(' · ')}
                          </p>
                          <Markdown
                            text={typeof context.compaction.summary === 'string' ? context.compaction.summary : ''}
                          />
                        </details>
                      )}
                    </>
                  )
                })())}
        </div>
      )}
    </div>
  )
}

export function CompactionDivider({ compaction, sessionId }: { compaction: Compaction; sessionId: string }) {
  const [summary, setSummary] = useState<string | null>(null)
  const [error, setError] = useState('')
  return (
    <details
      className="my-4 border-t border-stroke pt-3 text-xs text-muted"
      onToggle={async event => {
        if (event.currentTarget.open && summary === null) {
          try {
            setSummary((await api.compaction(sessionId, compaction.id)).summary)
          } catch (e) {
            setError(String(e))
          }
        }
      }}
    >
      <summary className="cursor-pointer text-center">
        Earlier messages summarized ({compaction.message_count} messages)
      </summary>
      <div className="mt-2 text-ink">{error || (summary === null ? 'Loading…' : <Markdown text={summary} />)}</div>
    </details>
  )
}
