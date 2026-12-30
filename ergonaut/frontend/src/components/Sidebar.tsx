import { useState } from 'react'
import { Link, NavLink, useLocation, useMatch, useNavigate } from 'react-router-dom'
import type { Bot, Session, SidebarPin } from '../api'
import { api } from '../api'
import BotIcon from './BotIcon'
import { pinIcon } from './Pins'
import { SlimRow, StatusDot, ThreadGroups } from './ThreadList'
import { TagChips } from './ThreadTags'
import { SessionSearch } from './SessionSearch'
import VersionFooter from './VersionFooter'

function SessionLink({ session, nested }: { session: Session; nested?: boolean }) {
  // The open chat is being read, so its reply is never shown as unread.
  const open = useMatch(`/s/${session.id}`)
  const unread = session.unread && !open
  return (
    <NavLink
      to={`/s/${session.id}`}
      className={({ isActive }) =>
        `flex items-center gap-2 truncate rounded-lg px-3 py-2 text-sm ${nested ? 'ml-3' : ''} ${
          isActive ? 'bg-indigo-tint font-medium text-ink' : 'hover:bg-raised'
        }`
      }
    >
      <StatusDot session={session} unread={!!unread} />
      {session.resolved_summary ? (
        <span
          className="flex min-w-0 flex-col"
          title={`Resolved${session.resolved_by ? ` by ${session.resolved_by}` : ''}: ${session.resolved_summary}`}
        >
          <span className="truncate">{session.title}</span>
          <span className="truncate text-xs text-muted">{session.resolved_summary}</span>
          {!!session.tags?.length && <TagChips tags={session.tags} max={2} compact />}
        </span>
      ) : (
        <span className="flex min-w-0 flex-col">
          <span className="truncate">{session.title}</span>
          {!!session.tags?.length && <TagChips tags={session.tags} max={2} compact />}
        </span>
      )}
      {!!session.open_out && (
        <span className="ml-auto shrink-0 text-xs text-zinc-400" title="Waiting on other threads">
          ⏳{session.open_out > 1 ? session.open_out : ''}
        </span>
      )}
    </NavLink>
  )
}

// The bot's name, opening its main chat (and showing that chat's state), or starting it.
function BotTitle({ bot, main, onStart }: { bot: Bot; main?: Session; onStart: () => void }) {
  const open = useMatch(main ? `/s/${main.id}` : '/__none__')
  const unread = !!main?.unread && !open
  const body = (
    <>
      <BotIcon bot={bot} />
      <span className="truncate">{bot.name}</span>
      {main && <StatusDot session={main} unread={unread} />}
      {!!main?.open_out && (
        <span className="text-xs font-normal text-zinc-400" title="Waiting on other threads">
          ⏳{main.open_out > 1 ? main.open_out : ''}
        </span>
      )}
    </>
  )
  const style = 'flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2 py-2 text-sm font-semibold text-ink'
  return main ? (
    <NavLink
      to={`/s/${main.id}`}
      title={bot.description || undefined}
      className={({ isActive }) => `${style} ${isActive ? 'bg-indigo-tint' : 'hover:bg-raised'}`}
    >
      {body}
    </NavLink>
  ) : (
    <button type="button" title="Start chatting" className={`${style} text-left hover:bg-raised`} onClick={onStart}>
      {body}
    </button>
  )
}

// A chat's pinned files under it; each opens in that chat's viewer.
function PinLinks({ session, pins, nested }: { session: Session; pins?: SidebarPin[]; nested?: boolean }) {
  if (!pins?.length) return null
  return (
    <>
      {pins.map(pin => (
        <Link
          key={pin.url}
          to={`/s/${session.id}?pin=${encodeURIComponent(pin.url)}&name=${encodeURIComponent(pin.name)}`}
          className={`block truncate rounded-md px-2 py-0.5 text-xs text-muted hover:bg-raised hover:text-ink ${nested ? 'ml-10' : 'ml-6'}`}
          title={pin.name}
        >
          {pinIcon(pin)} {pin.name}
        </Link>
      ))}
    </>
  )
}

function needsAttention(session: Session): boolean {
  return (
    session.status !== 'completed' &&
    session.bucket !== 'resolved' &&
    (session.bucket === 'waiting' || !!session.attention)
  )
}

function isWorking(session: Session): boolean {
  return (
    session.status !== 'completed' &&
    session.bucket !== 'resolved' &&
    (!!session.busy || session.bucket === 'working' || (session.workers_running ?? 0) > 0)
  )
}

function matchesSession(session: Session, needle: string): boolean {
  if (session.title.toLocaleLowerCase().includes(needle)) return true
  if (session.status_line?.toLocaleLowerCase().includes(needle)) return true
  if (session.resolved_summary?.toLocaleLowerCase().includes(needle)) return true
  return !!session.tags?.some(tag => tag.toLocaleLowerCase().includes(needle))
}

export function Sidebar({
  bots,
  sessions,
  pins,
  botErrors = [],
  onChange,
}: {
  bots: Bot[]
  sessions: Session[]
  pins: Record<string, SidebarPin[]>
  botErrors?: { folder: string; name: string; error: string }[]
  onChange: () => void
}) {
  const navigate = useNavigate()
  const location = useLocation()
  const [expandedBots, setExpandedBots] = useState<Record<string, boolean>>({})
  const [filterQuery, setFilterQuery] = useState('')

  const activeSessionMatch = location.pathname.match(/^\/s\/([^/]+)/)
  const activeSessionId = activeSessionMatch?.[1]
  const activeTagLens = new URLSearchParams(location.search).get('tag') || ''
  const needle = filterQuery.trim().toLocaleLowerCase()
  const isFiltering = needle.length > 0

  async function openChat(bot: Bot, name: string, tagSlug?: string) {
    const chat = await api.openChat(bot.name, name)
    onChange()
    navigate(tagSlug ? `/s/${chat.id}?tag=${encodeURIComponent(tagSlug)}` : `/s/${chat.id}`)
  }

  function openTopicLens(bot: Bot, main: Session | undefined, slug: string) {
    const qs = `?tag=${encodeURIComponent(slug)}`
    if (main) {
      navigate(`/s/${main.id}${qs}`)
      return
    }
    void openChat(bot, 'main', slug)
  }

  function updateFilter(value: string) {
    setFilterQuery(value)
    if (!value.trim()) setExpandedBots({})
  }

  function toggleBotThreads(botName: string) {
    setExpandedBots(prev => ({ ...prev, [botName]: !prev[botName] }))
  }

  const waitingAll = sessions.filter(s => s.bucket === 'waiting' && s.status !== 'completed').length

  function newThread(bot: Bot) {
    navigate(`/bots/${bot.name}/new-thread`)
  }

  const renderedBots = bots
    .map(bot => {
      const mine = sessions.filter(s => s.bot === bot.name)
      const chats = bot.chats?.length ? bot.chats : [{ name: 'main', description: '', session_id: bot.root_session_id }]
      const main = mine.find(s => s.id === chats.find(c => c.name === 'main')?.session_id)
      const namedChats = chats.filter(chat => chat.name !== 'main')
      const threads = mine.filter(s => s.role === 'thread')
      const botMatches =
        !isFiltering ||
        bot.name.toLocaleLowerCase().includes(needle) ||
        bot.description.toLocaleLowerCase().includes(needle)
      const matchingChats = isFiltering
        ? namedChats.filter(chat => {
            const session = mine.find(s => s.id === chat.session_id)
            return (
              chat.name.toLocaleLowerCase().includes(needle) ||
              chat.description.toLocaleLowerCase().includes(needle) ||
              (session ? matchesSession(session, needle) : false)
            )
          })
        : namedChats
      const matchingThreads = isFiltering ? threads.filter(thread => matchesSession(thread, needle)) : threads
      const mainMatches = isFiltering && main ? matchesSession(main, needle) : false
      const messageTags = bot.message_tags ?? []
      const matchingTopicTags = isFiltering
        ? messageTags.filter(
            t => t.label.toLocaleLowerCase().includes(needle) || t.slug.toLocaleLowerCase().includes(needle),
          )
        : messageTags
      const visible =
        !isFiltering ||
        botMatches ||
        mainMatches ||
        matchingChats.length > 0 ||
        matchingThreads.length > 0 ||
        matchingTopicTags.length > 0
      return {
        bot,
        mine,
        main,
        visibleNamedChats: isFiltering && !botMatches ? matchingChats : namedChats,
        threads,
        matchingThreads,
        matchingTopicTags: isFiltering && !botMatches ? matchingTopicTags : messageTags,
        botMatches,
        visible,
      }
    })
    .filter(entry => entry.visible)

  return (
    <nav className="flex h-full flex-col gap-4 overflow-y-auto p-4" aria-label="Sidebar">
      <div className="flex items-center gap-1">
        <Link to="/" className="sidebar-brand min-w-0 flex-1 px-2 py-2.5">
          ERGONAUT_
        </Link>
        <NavLink
          to="/threads"
          end
          aria-label={`Threads (${waitingAll})`}
          title={`Threads (${waitingAll})`}
          className={({ isActive }) =>
            `flex items-center gap-1 rounded-lg p-2 text-muted ${isActive ? 'bg-indigo-tint text-ink' : 'hover:bg-raised hover:text-ink'}`
          }
        >
          <svg
            aria-hidden="true"
            width="18"
            height="18"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
          >
            <path d="M4 5h16v11H8l-4 3z" />
            <path d="M8 9h8M8 12h6" />
          </svg>
          {!!waitingAll && (
            <span aria-hidden="true" className="rounded-full bg-accent px-1.5 text-xs font-semibold text-white">
              {waitingAll}
            </span>
          )}
        </NavLink>
        <SessionSearch />
      </div>
      <div className="relative">
        <input
          type="search"
          value={filterQuery}
          onChange={e => updateFilter(e.target.value)}
          onKeyDown={e => {
            if (e.key === 'Escape' && filterQuery) {
              e.stopPropagation()
              updateFilter('')
            }
          }}
          placeholder="Filter bots & threads…"
          aria-label="Filter bots and threads"
          className="w-full rounded-lg border border-stroke bg-surface px-2.5 py-1.5 pr-7 text-xs text-ink placeholder:text-muted focus:border-accent"
        />
        {filterQuery && (
          <button
            type="button"
            aria-label="Clear sidebar filter"
            onClick={() => updateFilter('')}
            className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded px-1 text-xs text-muted hover:bg-raised hover:text-ink"
          >
            ×
          </button>
        )}
      </div>
      {botErrors.map(e => (
        <div
          key={e.folder}
          title={`${e.folder}\n${e.error}`}
          className="rounded-md border border-red-300 bg-red-50 px-2 py-1 text-xs text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300"
        >
          ⚠ {e.name} didn't load: <span className="break-words">{e.error.slice(0, 160)}</span>
        </div>
      ))}
      <div className="px-2 text-xs font-semibold uppercase tracking-wide text-muted">Bots</div>
      {renderedBots.map(
        ({ bot, mine, main, visibleNamedChats, threads, matchingThreads, matchingTopicTags, botMatches }) => {
          const needsYouCount = mine.filter(needsAttention).length
          const workingCount = mine.filter(isWorking).length
          const waitingThreadsCount = threads.filter(needsAttention).length
          const shownThreads = isFiltering
            ? matchingThreads.length > 0
              ? matchingThreads
              : botMatches
                ? threads
                : []
            : threads
          const isExpanded = isFiltering
            ? matchingThreads.length > 0 || !!expandedBots[bot.name]
            : !!expandedBots[bot.name]
          const activeThread = activeSessionId ? threads.find(t => t.id === activeSessionId) : undefined
          const collapsedThreads = threads.filter(t => needsAttention(t) || t.id === activeThread?.id)
          const showMemory = bot.knowledge && (!isFiltering || botMatches || 'memory'.includes(needle))

          return (
            <section key={bot.name} data-bot={bot.name} className="space-y-1">
              <div className="flex items-center gap-1">
                <BotTitle bot={bot} main={main} onStart={() => openChat(bot, 'main')} />
                <Link
                  to={`/bots/${bot.name}`}
                  title="Bot options: tools and skills"
                  aria-label={`${bot.name} options`}
                  className="rounded px-1 text-sm text-muted hover:bg-raised hover:text-ink"
                >
                  ⚙
                </Link>
                {bot.orchestration && (
                  <button
                    type="button"
                    className="rounded px-1.5 text-xs text-muted hover:bg-raised hover:text-ink"
                    title="New thread"
                    onClick={() => newThread(bot)}
                  >
                    + thread
                  </button>
                )}
              </div>
              {(needsYouCount > 0 || workingCount > 0) && (
                <div className="ml-8 flex flex-wrap items-center gap-1.5" data-bot-badges={bot.name}>
                  {needsYouCount > 0 &&
                    (waitingThreadsCount > 0 ? (
                      <button
                        type="button"
                        aria-expanded={isExpanded}
                        onClick={() => toggleBotThreads(bot.name)}
                        title="Toggle threads needing your attention"
                        className="inline-flex items-center gap-1 rounded-full bg-amber-tint px-2 py-0.5 text-[11px] font-medium text-warning hover:brightness-95"
                      >
                        <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-amber-400" />
                        <span>{needsYouCount} needs you</span>
                      </button>
                    ) : (
                      <span className="inline-flex items-center gap-1 rounded-full bg-amber-tint px-2 py-0.5 text-[11px] font-medium text-warning">
                        <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-amber-400" />
                        <span>{needsYouCount} needs you</span>
                      </span>
                    ))}
                  {workingCount > 0 && (
                    <span className="inline-flex items-center gap-1 rounded-full bg-teal-tint px-2 py-0.5 text-[11px] font-medium text-teal">
                      <span
                        aria-hidden="true"
                        className="h-2 w-2 animate-spin rounded-full border-[1.5px] border-current border-t-transparent"
                      />
                      <span>{workingCount} working</span>
                    </span>
                  )}
                </div>
              )}
              {main && <PinLinks session={main} pins={pins[main.id]} />}
              {matchingTopicTags.length > 0 && (
                <div
                  className="ml-6 flex flex-wrap items-center gap-1 py-0.5"
                  data-bot-topic-tags={bot.name}
                  aria-label={`${bot.name} topics`}
                >
                  {matchingTopicTags.map(tag => {
                    const isActive = !!main && activeSessionId === main.id && activeTagLens === tag.slug
                    return (
                      <button
                        key={tag.slug}
                        type="button"
                        title={tag.description || tag.label}
                        aria-pressed={isActive}
                        onClick={() => openTopicLens(bot, main, tag.slug)}
                        className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] leading-4 transition-colors ${
                          isActive
                            ? 'border-accent/50 bg-indigo-tint font-medium text-ink'
                            : 'border-stroke/80 bg-surface/70 text-muted hover:border-stroke hover:bg-raised hover:text-ink'
                        }`}
                      >
                        {tag.icon && <span aria-hidden="true">{tag.icon}</span>}
                        <span className="truncate">{tag.label}</span>
                      </button>
                    )
                  })}
                </div>
              )}
              {visibleNamedChats.map(chat => {
                const session = mine.find(s => s.id === chat.session_id)
                return session ? (
                  <div key={chat.name}>
                    <SessionLink session={session} />
                    <PinLinks session={session} pins={pins[session.id]} />
                  </div>
                ) : (
                  <button
                    key={chat.name}
                    type="button"
                    title={chat.description || undefined}
                    className="w-full rounded-md px-2 py-1 text-left text-sm text-accent hover:bg-raised"
                    onClick={() => openChat(bot, chat.name)}
                  >
                    Open {chat.description || chat.name}
                  </button>
                )
              })}
              {!!shownThreads.length && (
                <div className="space-y-1 pt-0.5" data-bot-threads={bot.name}>
                  <div className="ml-3 flex items-center gap-1">
                    <button
                      type="button"
                      aria-expanded={isExpanded}
                      aria-controls={`sidebar-threads-${bot.name}`}
                      onClick={() => toggleBotThreads(bot.name)}
                      className="flex min-w-0 flex-1 items-center gap-1.5 rounded-md px-2 py-1 text-left text-xs font-medium text-muted hover:bg-raised hover:text-ink"
                    >
                      <span aria-hidden="true" className="w-2.5 text-[10px]">
                        {isExpanded ? '▾' : '▸'}
                      </span>
                      <span>Threads</span>
                      <span className="tabular-nums text-muted">({shownThreads.length})</span>
                    </button>
                    <Link
                      to={`/threads?bot=${encodeURIComponent(bot.name)}`}
                      title={`Open all ${bot.name} threads`}
                      aria-label={`All ${bot.name} threads`}
                      className="shrink-0 rounded-md px-1.5 py-1 text-xs text-muted hover:bg-raised hover:text-ink"
                    >
                      All ⤢
                    </Link>
                  </div>
                  {!isExpanded && !isFiltering && collapsedThreads.length > 0 && (
                    <div data-collapsed-threads={bot.name}>
                      {collapsedThreads.map(thread => (
                        <div
                          key={thread.id}
                          data-active-thread={thread.id === activeThread?.id ? thread.id : undefined}
                          data-attention-thread={needsAttention(thread) ? thread.id : undefined}
                        >
                          <SlimRow session={thread} />
                          <PinLinks session={thread} pins={pins[thread.id]} nested />
                        </div>
                      ))}
                    </div>
                  )}
                  {isExpanded && (
                    <div id={`sidebar-threads-${bot.name}`}>
                      <ThreadGroups
                        sessions={shownThreads}
                        scope={`sidebar.${bot.name}`}
                        activeSessionId={activeSessionId}
                        expandAll={isFiltering && matchingThreads.length > 0}
                        after={t => <PinLinks session={t} pins={pins[t.id]} nested />}
                      />
                    </div>
                  )}
                </div>
              )}
              {showMemory && (
                <NavLink
                  to={`/bots/${bot.name}/kb`}
                  className={({ isActive }) =>
                    `ml-2 block rounded-md px-2 py-1 text-sm text-muted ${
                      isActive ? 'bg-indigo-tint font-medium text-ink' : 'hover:bg-raised hover:text-ink'
                    }`
                  }
                >
                  Memory
                </NavLink>
              )}
            </section>
          )
        },
      )}
      {!bots.length && <p className="px-2 text-sm text-muted">No bots are loaded. Set ERGONAUT_BOTS and restart.</p>}
      {!!bots.length && isFiltering && !renderedBots.length && (
        <div className="px-2 py-1 text-xs text-muted">
          No bots or threads match “{filterQuery.trim()}”.{' '}
          <button type="button" onClick={() => updateFilter('')} className="text-accent hover:underline">
            Clear
          </button>
        </div>
      )}
      <div className="mt-auto border-t border-stroke pt-4">
        <VersionFooter />
      </div>
    </nav>
  )
}
