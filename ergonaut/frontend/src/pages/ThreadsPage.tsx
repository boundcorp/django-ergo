import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import type { Bot, Session, SidebarPin, TagHints, User } from '../api'
import { api } from '../api'
import { DashboardWorkspace, DirectoryNotice } from '../components/DashboardWorkspace'
import type { DirectoryState } from '../components/DashboardWorkspace'
import { groupOf, ThreadGroups } from '../components/ThreadList'
import { buildTagSuggestions, TagFilterControl } from '../components/ThreadTags'

/** Include all threads and open main/named chats, preserving the dashboard's existing scope. */
export function dashboardSessions(sessions: Session[], bot: string) {
  return sessions.filter(s => (!bot || s.bot === bot) && (s.role === 'thread' || s.status !== 'completed'))
}

export function ThreadsPage({
  user,
  bots,
  sessions,
  pins,
  state,
  onChange,
}: {
  user: User
  bots: Bot[]
  sessions: Session[]
  pins: Record<string, SidebarPin[]>
  state: DirectoryState
  onChange: () => Promise<void>
}) {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const bot = params.get('bot') || ''
  const activeTags = params.getAll('tag').filter(Boolean)
  const tagKey = activeTags.join('\u0000')
  const [filteredSessions, setFilteredSessions] = useState<Session[] | null>(null)
  const [tagError, setTagError] = useState('')
  const [botHints, setBotHints] = useState<TagHints | null>(null)
  const requestIdRef = useRef(0)

  const updateFilters = useCallback(
    (nextBot: string, nextTags: string[]) => {
      const next = new URLSearchParams()
      if (nextBot) next.set('bot', nextBot)
      for (const t of nextTags) {
        if (t) next.append('tag', t)
      }
      setParams(next)
    },
    [setParams],
  )

  const loadFiltered = useCallback(async () => {
    const requestId = ++requestIdRef.current
    if (!activeTags.length) {
      setFilteredSessions(null)
      setTagError('')
      return
    }
    try {
      const rows = await api.sessions({ bot, tag: activeTags })
      if (requestId !== requestIdRef.current) return
      setFilteredSessions(rows)
      setTagError('')
    } catch (e) {
      if (requestId !== requestIdRef.current) return
      setTagError(e instanceof Error ? e.message : String(e))
    }
  }, [bot, tagKey])

  useEffect(() => {
    void loadFiltered()
    return () => {
      requestIdRef.current += 1
    }
  }, [loadFiltered])

  useEffect(() => {
    if (!bot) {
      setBotHints(null)
      return
    }
    let cancelled = false
    api
      .botTags(bot)
      .then(hints => {
        if (!cancelled) setBotHints(hints)
      })
      .catch(() => {
        if (!cancelled) setBotHints(null)
      })
    return () => {
      cancelled = true
    }
  }, [bot])

  const suggestions = useMemo(() => buildTagSuggestions(botHints, sessions), [botHints, sessions])
  const baseSessions = activeTags.length ? (filteredSessions ?? []) : sessions
  const shown = dashboardSessions(baseSessions, bot)
  const waiting = shown.filter(s => s.bucket === 'waiting').length
  const review = shown.filter(s => s.bucket === 'review').length
  const working = shown.filter(s => s.bucket === 'working').length
  const unread = shown.filter(s => s.unread).length

  async function refreshAll() {
    await Promise.all([onChange(), activeTags.length ? loadFiltered() : Promise.resolve()])
  }

  return (
    <div className="page-content dashboard-page h-full overflow-y-auto">
      <header className="dashboard-header">
        <div className="min-w-0">
          <p className="eyebrow">{user.first_name || user.username}’s workspace</p>
          <h1 className="page-title mt-2">Threads</h1>
          <p className="page-lede mt-3">
            {state === 'loading'
              ? 'Checking your threads…'
              : state === 'error' && !sessions.length
                ? 'Workspace updates are unavailable.'
                : waiting
                  ? `${waiting} thread${waiting > 1 ? 's need' : ' needs'} your input.`
                  : 'Nothing is waiting on you.'}
            {review ? ` ${review} ready for review.` : ''}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <button type="button" onClick={() => navigate(-1)} className="dashboard-action">
            Back
          </button>
          <a href="#dashboard-start" className="dashboard-action dashboard-action-primary">
            New thread <span aria-hidden="true">+</span>
          </a>
        </div>
      </header>
      <DirectoryNotice state={state} onRetry={() => refreshAll().catch(() => {})} />
      {(state === 'ready' || shown.length > 0) && (
        <nav className="dashboard-overview" aria-label="Jump to loaded thread activity">
          {[
            {
              count: waiting,
              label: 'Waiting on you',
              tone: 'text-warning',
              first: shown.find(s => s.bucket === 'waiting'),
            },
            {
              count: review,
              label: 'Ready for review',
              tone: 'text-accent',
              first: shown.find(s => s.bucket === 'review'),
            },
            { count: working, label: 'Working', tone: 'text-teal', first: shown.find(s => s.bucket === 'working') },
            { count: unread, label: 'Unread replies', tone: 'text-ink', first: shown.find(s => s.unread) },
          ].map(({ count, label, tone, first }) =>
            first ? (
              <a key={label} href={`#page-${groupOf(first)}`} className="dashboard-overview-item hover:bg-raised">
                <span className={`font-display text-lg font-bold ${tone}`}>{count}</span>
                <span className="text-xs text-muted">{label}</span>
                <span aria-hidden="true" className="ml-auto text-muted">
                  ↓
                </span>
              </a>
            ) : (
              <span key={label} className="dashboard-overview-item">
                <span className={`font-display text-lg font-bold ${tone}`}>{count}</span>
                <span className="text-xs text-muted">{label}</span>
              </span>
            ),
          )}
        </nav>
      )}
      <div className="dashboard-layout">
        <section aria-labelledby="dashboard-threads-title" className="min-w-0">
          <div className="mb-4 flex flex-wrap items-center gap-3">
            <h2 id="dashboard-threads-title" className="font-display text-lg font-bold">
              {bot || 'All bots'} <span className="text-sm font-normal text-muted">· {shown.length} conversations</span>
            </h2>
          </div>
          <div className="dashboard-filters mb-3" role="group" aria-label="Filter threads by bot">
            {['', ...bots.map(b => b.name)].map(choice => (
              <button
                key={choice || 'all'}
                type="button"
                aria-pressed={bot === choice}
                onClick={() => updateFilters(choice, activeTags)}
                className={`dashboard-filter ${bot === choice ? 'border-accent bg-indigo-tint text-accent-soft' : 'border-stroke text-muted hover:bg-raised'}`}
              >
                {choice || 'All bots'}
              </button>
            ))}
          </div>
          <TagFilterControl
            value={activeTags}
            onChange={nextTags => updateFilters(bot, nextTags)}
            suggestions={suggestions}
            error={tagError}
            className="mb-5"
          />
          {shown.length ? (
            <ThreadGroups
              sessions={shown}
              scope="page"
              full
              onChange={() => refreshAll().catch(() => {})}
              onTagClick={tag => {
                if (!activeTags.includes(tag)) updateFilters(bot, [...activeTags, tag])
              }}
            />
          ) : state === 'ready' ? (
            <div className="surface-card p-6">
              <h3 className="font-semibold">
                {activeTags.length
                  ? 'No threads match those tags'
                  : bot
                    ? `No threads with ${bot} yet`
                    : 'A clear workspace'}
              </h3>
              <p className="mt-2 text-sm text-muted">
                {activeTags.length
                  ? 'Adjust or clear the tag filters to see more threads.'
                  : 'Start a thread with a bot. Its progress, questions and pull requests will appear here.'}
              </p>
              {!activeTags.length && (
                <a href="#dashboard-start" className="dashboard-text-link mt-4 inline-flex">
                  Choose a bot →
                </a>
              )}
            </div>
          ) : null}
        </section>
        {(bots.length > 0 || state === 'ready') && <DashboardWorkspace bots={bots} sessions={sessions} pins={pins} />}
      </div>
    </div>
  )
}
