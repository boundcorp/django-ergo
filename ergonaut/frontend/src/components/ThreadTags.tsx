import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { Session, TagHints } from '../api'

export type TagSuggestion = { tag: string; description?: string }

/** Build flattened autocomplete suggestions from bot hints and existing session tags. */
export function buildTagSuggestions(hints?: TagHints | null, sessions: Session[] = []): TagSuggestion[] {
  const seen = new Map<string, string>()
  for (const keyHint of hints?.keys ?? []) {
    if (keyHint.values.length) {
      for (const val of keyHint.values) {
        seen.set(`${keyHint.key}:${val.value}`, val.description || keyHint.description || '')
      }
    } else {
      seen.set(keyHint.key, keyHint.description || '')
    }
  }
  for (const s of sessions) {
    for (const t of s.tags ?? []) {
      if (!seen.has(t)) seen.set(t, '')
    }
  }
  return Array.from(seen.entries()).map(([tag, description]) => ({ tag, description }))
}

/** Compact, subtle tag chips with optional +N overflow cap and removal/click handlers. */
export function TagChips({
  tags,
  max,
  compact = false,
  onClick,
  onRemove,
}: {
  tags?: string[]
  max?: number
  compact?: boolean
  onClick?: (tag: string) => void
  onRemove?: (tag: string) => void
}) {
  if (!tags?.length) return null
  const limit = max && max > 0 ? max : tags.length
  const visible = tags.slice(0, limit)
  const overflow = tags.length - visible.length
  const baseClass = compact
    ? 'inline-flex max-w-[11rem] items-center gap-1 rounded-full border border-stroke/80 bg-raised/70 px-1.5 py-0 text-[10px] leading-4 text-muted'
    : 'inline-flex max-w-[14rem] items-center gap-1 rounded-full border border-stroke bg-raised px-2 py-0.5 text-[11px] leading-4 text-muted'

  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      {visible.map(tag => (
        <span key={tag} className={baseClass} title={tag}>
          {onClick ? (
            <button
              type="button"
              onClick={e => {
                e.preventDefault()
                e.stopPropagation()
                onClick(tag)
              }}
              className="truncate hover:text-ink"
            >
              {tag}
            </button>
          ) : (
            <span className="truncate">{tag}</span>
          )}
          {onRemove && (
            <button
              type="button"
              aria-label={`Remove tag ${tag}`}
              onClick={e => {
                e.preventDefault()
                e.stopPropagation()
                onRemove(tag)
              }}
              className="shrink-0 rounded-full px-0.5 text-muted hover:text-danger"
            >
              ×
            </button>
          )}
        </span>
      ))}
      {overflow > 0 && (
        <span
          className={
            compact
              ? 'text-[10px] text-muted'
              : 'rounded-full border border-stroke/70 px-1.5 py-0.5 text-[11px] leading-4 text-muted'
          }
          title={tags.slice(limit).join(', ')}
        >
          +{overflow}
        </span>
      )}
    </span>
  )
}

/** Multi-term tag filter bar supporting exact, wildcard, negation, and comma-OR grammar. */
export function TagFilterControl({
  value,
  onChange,
  suggestions = [],
  error = '',
  className = '',
}: {
  value: string[]
  onChange: (next: string[]) => void
  suggestions?: TagSuggestion[]
  error?: string
  className?: string
}) {
  const [draft, setDraft] = useState('')
  const listId = useId()
  const inputRef = useRef<HTMLInputElement>(null)

  const filterSuggestions = useMemo(() => {
    const active = new Set(value)
    const keys = new Set<string>()
    const out: TagSuggestion[] = []
    for (const s of suggestions) {
      const key = s.tag.split(':')[0]
      if (key && !keys.has(key)) {
        keys.add(key)
        if (!active.has(`${key}:*`)) out.push({ tag: `${key}:*`, description: `Any ${key} tag` })
      }
      if (!active.has(s.tag)) out.push(s)
    }
    return out
  }, [suggestions, value])

  function addTerm(raw: string) {
    const trimmed = raw.trim()
    if (!trimmed) return
    if (!value.includes(trimmed)) {
      onChange([...value, trimmed])
    }
    setDraft('')
  }

  function removeTerm(term: string) {
    onChange(value.filter(item => item !== term))
  }

  return (
    <div className={`space-y-1.5 ${className}`}>
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={e => {
          e.preventDefault()
          addTerm(draft)
        }}
      >
        <input
          ref={inputRef}
          list={filterSuggestions.length ? listId : undefined}
          value={draft}
          onChange={e => setDraft(e.target.value)}
          placeholder="Filter tags (e.g. project:storytime, -kind:ops)"
          aria-label="Filter by tag"
          className="min-w-56 flex-1 rounded-card border border-stroke bg-raised px-3 py-1.5 text-xs text-ink focus-visible:outline-2 focus-visible:outline-accent"
        />
        {filterSuggestions.length > 0 && (
          <datalist id={listId}>
            {filterSuggestions.map(s => (
              <option key={s.tag} value={s.tag}>
                {s.description || s.tag}
              </option>
            ))}
          </datalist>
        )}
        <button
          type="submit"
          disabled={!draft.trim()}
          className="rounded-control border border-stroke px-2.5 py-1.5 text-xs font-medium text-ink hover:bg-raised disabled:opacity-50"
        >
          Add filter
        </button>
        {value.length > 0 && (
          <button
            type="button"
            onClick={() => onChange([])}
            className="rounded-control px-2 py-1.5 text-xs text-muted hover:text-ink"
          >
            Clear tags
          </button>
        )}
      </form>
      {value.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5" role="list" aria-label="Active tag filters">
          {value.map(term => (
            <span
              key={term}
              role="listitem"
              className="inline-flex items-center gap-1 rounded-full border border-accent/40 bg-indigo-tint px-2 py-0.5 text-xs text-accent-soft"
            >
              <span>{term}</span>
              <button
                type="button"
                aria-label={`Remove tag filter ${term}`}
                onClick={() => removeTerm(term)}
                className="rounded-full px-0.5 hover:text-danger"
              >
                ×
              </button>
            </span>
          ))}
        </div>
      )}
      {error && (
        <p className="text-xs text-danger" role="alert">
          {error}
        </p>
      )}
    </div>
  )
}

/** Inline tag editor beside the session title in Chat. */
export function InlineTagEditor({
  tags,
  hints,
  onPatch,
}: {
  tags: string[]
  hints?: TagHints | null
  onPatch: (body: { add?: string[]; remove?: string[] }) => Promise<void>
}) {
  const [adding, setAdding] = useState(false)
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const inputRef = useRef<HTMLInputElement>(null)
  const listId = useId()

  const suggestions = useMemo(() => buildTagSuggestions(hints).filter(s => !tags.includes(s.tag)), [hints, tags])

  useEffect(() => {
    if (adding) inputRef.current?.focus()
  }, [adding])

  async function addTag(raw: string) {
    const trimmed = raw.trim()
    if (!trimmed) return
    setBusy(true)
    setError('')
    try {
      await onPatch({ add: [trimmed] })
      setDraft('')
      setAdding(false)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  async function removeTag(tag: string) {
    setBusy(true)
    setError('')
    try {
      await onPatch({ remove: [tag] })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-1.5" aria-label="Thread tags">
      <TagChips tags={tags} onRemove={busy ? undefined : removeTag} />
      {adding ? (
        <form
          className="inline-flex items-center gap-1"
          onSubmit={e => {
            e.preventDefault()
            void addTag(draft)
          }}
          onKeyDown={e => {
            if (e.key === 'Escape') {
              e.preventDefault()
              setAdding(false)
              setError('')
            }
          }}
        >
          <input
            ref={inputRef}
            autoFocus
            list={suggestions.length ? listId : undefined}
            value={draft}
            onChange={e => setDraft(e.target.value)}
            placeholder="key:value"
            aria-label="Add thread tag"
            disabled={busy}
            className="w-36 rounded-full border border-stroke bg-raised px-2.5 py-0.5 text-xs text-ink focus-visible:outline-2 focus-visible:outline-accent"
          />
          {suggestions.length > 0 && (
            <datalist id={listId}>
              {suggestions.map(s => (
                <option key={s.tag} value={s.tag}>
                  {s.description || s.tag}
                </option>
              ))}
            </datalist>
          )}
          <button
            type="submit"
            disabled={busy || !draft.trim()}
            className="rounded-full border border-stroke px-2 py-0.5 text-xs text-ink hover:bg-raised disabled:opacity-50"
          >
            {busy ? '…' : 'Add'}
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setAdding(false)
              setError('')
            }}
            className="rounded-full px-1.5 py-0.5 text-xs text-muted hover:text-ink"
          >
            Cancel
          </button>
        </form>
      ) : (
        <button
          type="button"
          onClick={() => {
            setError('')
            setAdding(true)
          }}
          className="rounded-full border border-dashed border-stroke px-2 py-0.5 text-[11px] leading-4 text-muted hover:border-accent hover:text-ink"
        >
          + tag
        </button>
      )}
      {error && (
        <span role="alert" className="text-xs text-danger">
          {error}
        </span>
      )}
    </div>
  )
}
