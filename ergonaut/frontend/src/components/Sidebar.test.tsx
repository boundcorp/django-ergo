import { afterEach, beforeEach, describe, expect, mock, test } from 'bun:test'
import { act } from 'react'
import type { Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from 'react-router-dom'
import type { Bot, Session, SidebarPin, User } from '../api'
import { api } from '../api'
import { Sidebar } from './Sidebar'
import { ThreadsPage } from '../pages/ThreadsPage'

function makeBot(name: string, overrides: Partial<Bot> = {}): Bot {
  const slug = name.toLowerCase()
  return {
    name,
    description: `${name} bot`,
    orchestration: true,
    knowledge: false,
    parent: '',
    root_session_id: `${slug}-main`,
    chats: [{ name: 'main', description: '', session_id: `${slug}-main` }],
    ...overrides,
  }
}

function makeSession(id: string, bot: string, overrides: Partial<Session> = {}): Session {
  return {
    id,
    title: `Session ${id}`,
    bot,
    role: 'thread',
    status: 'active',
    parent_id: `${bot}-main`,
    username: 'alice',
    created_at: '2026-10-12T10:00:00Z',
    updated_at: '2026-10-12T10:00:00Z',
    last_activity: '2026-10-12T10:00:00Z',
    bucket: 'idle',
    ...overrides,
  }
}

function buildFiftyFiveThreadDataset(): { bots: Bot[]; sessions: Session[]; pins: Record<string, SidebarPin[]> } {
  const bots: Bot[] = [
    makeBot('BoundCorp', {
      knowledge: true,
      chats: [
        { name: 'main', description: '', session_id: 'boundcorp-main' },
        { name: 'ops', description: 'Operations chat', session_id: 'boundcorp-ops' },
      ],
    }),
    makeBot('Devbox'),
    makeBot('Storytime', { knowledge: true }),
    makeBot('Helper'),
  ]

  const sessions: Session[] = [
    makeSession('boundcorp-main', 'BoundCorp', { role: 'main', title: 'BoundCorp main', bucket: 'idle' }),
    makeSession('boundcorp-ops', 'BoundCorp', { role: 'chat', title: 'Operations', bucket: 'idle' }),
    makeSession('devbox-main', 'Devbox', { role: 'main', title: 'Devbox main', bucket: 'working', busy: true }),
    makeSession('storytime-main', 'Storytime', { role: 'main', title: 'Storytime main', bucket: 'idle' }),
    makeSession('helper-main', 'Helper', { role: 'main', title: 'Helper main', bucket: 'idle' }),
  ]

  // 55 open threads distributed across the 4 bots (mix of waiting, working, review, idle).
  const distribution: Array<{ bot: string; waiting: number; working: number; review: number; idle: number }> = [
    { bot: 'BoundCorp', waiting: 2, working: 2, review: 1, idle: 10 }, // 15
    { bot: 'Devbox', waiting: 1, working: 3, review: 1, idle: 15 }, // 20
    { bot: 'Storytime', waiting: 0, working: 1, review: 1, idle: 10 }, // 12
    { bot: 'Helper', waiting: 0, working: 0, review: 0, idle: 8 }, // 8
  ]

  let seq = 1
  for (const spec of distribution) {
    for (let i = 0; i < spec.waiting; i++) {
      const id = `${spec.bot.toLowerCase()}-waiting-${seq++}`
      sessions.push(
        makeSession(id, spec.bot, {
          title: `${spec.bot} needs approval ${i + 1}`,
          bucket: 'waiting',
          waiting_for: 'approval',
          attention: true,
          last_activity: `2026-10-12T12:${String(seq).padStart(2, '0')}:00Z`,
        }),
      )
    }
    for (let i = 0; i < spec.working; i++) {
      const id = `${spec.bot.toLowerCase()}-working-${seq++}`
      sessions.push(
        makeSession(id, spec.bot, {
          title: `${spec.bot} active work ${i + 1}`,
          bucket: 'working',
          busy: true,
          last_activity: `2026-10-12T11:${String(seq).padStart(2, '0')}:00Z`,
        }),
      )
    }
    for (let i = 0; i < spec.review; i++) {
      const id = `${spec.bot.toLowerCase()}-review-${seq++}`
      sessions.push(
        makeSession(id, spec.bot, {
          title: `${spec.bot} PR ready ${i + 1}`,
          bucket: 'review',
          last_activity: `2026-10-12T10:${String(seq).padStart(2, '0')}:00Z`,
        }),
      )
    }
    for (let i = 0; i < spec.idle; i++) {
      const id = `${spec.bot.toLowerCase()}-idle-${seq++}`
      const isBilling = spec.bot === 'Devbox' && i === 7
      sessions.push(
        makeSession(id, spec.bot, {
          title: isBilling ? 'Fix billing invoice webhook' : `${spec.bot} background thread ${i + 1}`,
          bucket: 'idle',
          last_activity: isBilling
            ? '2026-10-11T23:59:00Z'
            : `2026-10-11T${String((i + 10) % 24).padStart(2, '0')}:00:00Z`,
        }),
      )
    }
  }

  return {
    bots,
    sessions,
    pins: {
      'boundcorp-main': [{ name: 'Runbook.md', url: '/pages/runbook' }],
    },
  }
}

const demoUser: User = {
  id: 'u1',
  username: 'alice',
  email: 'alice@example.com',
  first_name: 'Alice',
  last_name: 'Tester',
}

let win: Window
let root: Root
let container: HTMLDivElement
const origVersion = api.version
const origSessions = api.sessions
const origBotTags = api.botTags

beforeEach(async () => {
  win = new Window({ url: 'http://localhost' })
  Object.assign(globalThis, {
    window: win,
    document: win.document,
    navigator: win.navigator,
    localStorage: win.localStorage,
    HTMLElement: win.HTMLElement,
    HTMLInputElement: win.HTMLInputElement,
    Event: win.Event,
    KeyboardEvent: win.KeyboardEvent,
    MouseEvent: win.MouseEvent,
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  api.version = mock(async () => {
    throw new Error('offline')
  }) as typeof api.version
  const { createRoot } = await import('react-dom/client')
  container = win.document.createElement('div')
  win.document.body.append(container)
  root = createRoot(container)
})

afterEach(() => {
  act(() => root.unmount())
  api.version = origVersion
  api.sessions = origSessions
  api.botTags = origBotTags
  win.happyDOM.close()
})

function setInput(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(win.HTMLInputElement.prototype, 'value')!.set!
  act(() => {
    setter.call(input, value)
    input.dispatchEvent(new win.Event('input', { bubbles: true }))
  })
}

describe('Bot-first Sidebar', () => {
  test('collapses 55 open threads by default, puts bots front-and-center, and shows quiet per-bot badges', () => {
    const { bots, sessions, pins } = buildFiftyFiveThreadDataset()
    const threadSessions = sessions.filter(s => s.role === 'thread')
    expect(threadSessions).toHaveLength(55)

    act(() => {
      root.render(
        <MemoryRouter initialEntries={['/']}>
          <Sidebar bots={bots} sessions={sessions} pins={pins} onChange={() => {}} />
        </MemoryRouter>,
      )
    })

    // All 4 bots are prominently rendered with direct links to main & named chats.
    const botSections = Array.from(container.querySelectorAll('section[data-bot]'))
    expect(botSections.map(el => el.getAttribute('data-bot'))).toEqual(['BoundCorp', 'Devbox', 'Storytime', 'Helper'])
    expect(container.querySelector('a[href="/s/boundcorp-main"]')).toBeTruthy()
    expect(container.querySelector('a[href="/s/boundcorp-ops"]')).toBeTruthy()
    expect(container.querySelector('a[href="/s/devbox-main"]')).toBeTruthy()
    expect(container.querySelector('a[href="/s/storytime-main"]')).toBeTruthy()
    expect(container.querySelector('a[href="/s/helper-main"]')).toBeTruthy()
    expect(container.textContent).toContain('Runbook.md')

    // Only the three waiting threads are surfaced on initial load.
    const renderedThreadLinks = Array.from(container.querySelectorAll('a[href^="/s/"]')).filter(a => {
      const href = a.getAttribute('href') || ''
      return !/-(main|ops)(\?|$)/.test(href)
    })
    expect(renderedThreadLinks).toHaveLength(3)

    // Quiet per-bot badges reflect waiting ("needs you") and working counts across bot chats/threads.
    const boundcorpBadges = container.querySelector('[data-bot-badges="BoundCorp"]')!
    expect(boundcorpBadges.textContent).toContain('2 needs you')
    expect(boundcorpBadges.textContent).toContain('2 working')

    const devboxBadges = container.querySelector('[data-bot-badges="Devbox"]')!
    expect(devboxBadges.textContent).toContain('1 needs you')
    expect(devboxBadges.textContent).toContain('4 working') // devbox-main + 3 working threads

    const storytimeBadges = container.querySelector('[data-bot-badges="Storytime"]')!
    expect(storytimeBadges.textContent).not.toContain('needs you')
    expect(storytimeBadges.textContent).toContain('1 working')

    expect(container.querySelector('[data-bot-badges="Helper"]')).toBeNull()

    // Each bot has a collapsed 1-click Threads (N) toggle and direct /threads?bot=<slug> link.
    for (const [botName, count] of [
      ['BoundCorp', 15],
      ['Devbox', 20],
      ['Storytime', 12],
      ['Helper', 8],
    ] as const) {
      const section = container.querySelector(`section[data-bot="${botName}"]`)!
      const toggle = section.querySelector(`button[aria-controls="sidebar-threads-${botName}"]`)!
      expect(toggle.getAttribute('aria-expanded')).toBe('false')
      expect(toggle.textContent).toContain(`Threads`)
      expect(toggle.textContent).toContain(`(${count})`)
      const allLink = section.querySelector(`a[href="/threads?bot=${encodeURIComponent(botName)}"]`)
      expect(allLink).toBeTruthy()
    }
  })

  test('1-click expand/collapse reveals threads inline for one bot without expanding siblings, and /threads?bot= filters ThreadsPage', async () => {
    const { bots, sessions, pins } = buildFiftyFiveThreadDataset()
    api.sessions = mock(async () => sessions) as typeof api.sessions
    api.botTags = mock(async () => ({ strict: false, keys: [] })) as typeof api.botTags

    const router = createMemoryRouter(
      [
        {
          path: '*',
          element: (
            <div>
              <Sidebar bots={bots} sessions={sessions} pins={pins} onChange={() => {}} />
              <Routes>
                <Route
                  path="/threads"
                  element={
                    <ThreadsPage
                      user={demoUser}
                      bots={bots}
                      sessions={sessions}
                      pins={pins}
                      state="ready"
                      onChange={async () => {}}
                    />
                  }
                />
              </Routes>
            </div>
          ),
        },
      ],
      { initialEntries: ['/'] },
    )

    act(() => {
      root.render(<RouterProvider router={router} />)
    })

    const boundcorpToggle = container.querySelector(
      'button[aria-controls="sidebar-threads-BoundCorp"]',
    ) as HTMLButtonElement
    const devboxToggle = container.querySelector('button[aria-controls="sidebar-threads-Devbox"]') as HTMLButtonElement

    // Click BoundCorp's Threads (15) toggle -> expands BoundCorp only (waiting/working/review + capped 3 idle).
    act(() => {
      boundcorpToggle.click()
    })
    expect(boundcorpToggle.getAttribute('aria-expanded')).toBe('true')
    expect(devboxToggle.getAttribute('aria-expanded')).toBe('false')

    const boundcorpPanel = container.querySelector('#sidebar-threads-BoundCorp')!
    expect(boundcorpPanel.textContent).toContain('BoundCorp needs approval 1')
    expect(boundcorpPanel.textContent).toContain('BoundCorp active work 1')
    // Idle stays capped at 3 + "Show 7 more" even when expanded.
    expect(boundcorpPanel.textContent).toContain('Show 7 more')
    expect(container.querySelector('#sidebar-threads-Devbox')).toBeNull()

    // Collapse back in 1 click.
    act(() => {
      boundcorpToggle.click()
    })
    expect(boundcorpToggle.getAttribute('aria-expanded')).toBe('false')
    expect(container.querySelector('#sidebar-threads-BoundCorp')).toBeNull()

    // Clicking Devbox's "1 needs you" badge also expands Devbox's threads in 1 click.
    const devboxNeedsYouBtn = Array.from(container.querySelectorAll('[data-bot-badges="Devbox"] button')).find(b =>
      b.textContent?.includes('1 needs you'),
    ) as HTMLButtonElement
    expect(devboxNeedsYouBtn).toBeTruthy()
    act(() => {
      devboxNeedsYouBtn.click()
    })
    expect(devboxToggle.getAttribute('aria-expanded')).toBe('true')
    expect(container.querySelector('#sidebar-threads-Devbox')?.textContent).toContain('Devbox needs approval 1')

    // Click direct /threads?bot=Devbox link and verify ThreadsPage reads ?bot=Devbox and filters properly.
    const allDevboxLink = container.querySelector('a[href="/threads?bot=Devbox"]') as HTMLAnchorElement
    await act(async () => {
      allDevboxLink.click()
    })
    expect(router.state.location.pathname).toBe('/threads')
    expect(router.state.location.search).toBe('?bot=Devbox')
    const devboxFilterBtn = Array.from(container.querySelectorAll('.dashboard-filters button')).find(
      b => b.textContent === 'Devbox',
    )
    expect(devboxFilterBtn?.getAttribute('aria-pressed')).toBe('true')
    expect(container.querySelector('#dashboard-threads-title')?.textContent).toContain('Devbox')
    expect(container.textContent).toContain('Fix billing invoice webhook')
    expect(container.querySelector('#dashboard-threads-title')?.textContent).not.toContain('BoundCorp')
  })

  test('keeps currently viewed thread visible and highlighted without expanding unrelated idle threads, including /voice and expanded capped groups', () => {
    const { bots, sessions, pins } = buildFiftyFiveThreadDataset()
    const targetThread = sessions.find(s => s.bot === 'Devbox' && s.title === 'Devbox background thread 1')! // oldest Devbox idle thread (beyond top-3 cap)

    act(() => {
      root.render(
        <MemoryRouter initialEntries={[`/s/${targetThread.id}/voice`]}>
          <Sidebar bots={bots} sessions={sessions} pins={pins} onChange={() => {}} />
        </MemoryRouter>,
      )
    })

    // Devbox's full thread list remains collapsed, yet the active thread is visible and marked current.
    const devboxToggle = container.querySelector('button[aria-controls="sidebar-threads-Devbox"]') as HTMLButtonElement
    expect(devboxToggle.getAttribute('aria-expanded')).toBe('false')
    const activeSlot = container.querySelector(`[data-active-thread="${targetThread.id}"]`)!
    expect(activeSlot).toBeTruthy()
    const activeLink = activeSlot.querySelector(`a[href="/s/${targetThread.id}"]`)!
    expect(activeLink.className).toContain('bg-indigo-tint')

    // Unrelated idle siblings are NOT rendered.
    const renderedThreadLinks = Array.from(container.querySelectorAll('a[href^="/s/"]')).filter(a => {
      const href = a.getAttribute('href') || ''
      return !/-(main|ops)(\?|$)/.test(href)
    })
    expect(renderedThreadLinks).toHaveLength(4)
    expect(renderedThreadLinks.some(link => link.getAttribute('href') === `/s/${targetThread.id}`)).toBe(true)

    // When expanded, the active thread remains visible even though it is beyond the top-3 Idle cap.
    act(() => {
      devboxToggle.click()
    })
    expect(devboxToggle.getAttribute('aria-expanded')).toBe('true')
    expect(container.querySelector(`#sidebar-threads-Devbox a[href="/s/${targetThread.id}"]`)).toBeTruthy()
  })

  test('collapsed rows surface attention and active threads once, with nested pins', () => {
    const bot = makeBot('Bot & Co')
    const attention = makeSession('attention', bot.name, { bucket: 'waiting', waiting_for: 'approval', unread: true })
    const active = makeSession('active', bot.name)
    const working = makeSession('working', bot.name, { bucket: 'working', busy: true })
    const idle = makeSession('idle', bot.name)
    const pins = {
      attention: [{ name: 'Attention pin', url: '/attention' }],
      active: [{ name: 'Active pin', url: '/active' }],
    }
    const sessions = [attention, active, working, idle]
    const render = (path: string) =>
      act(() =>
        root.render(
          <MemoryRouter key={path} initialEntries={[path]}>
            <Sidebar bots={[bot]} sessions={sessions} pins={pins} onChange={() => {}} />
          </MemoryRouter>,
        ),
      )
    render('/s/active#msg-3')
    const collapsed = container.querySelector('[data-collapsed-threads]')!
    expect(collapsed.querySelector('[data-attention-thread="attention"]')?.textContent).toContain('Attention pin')
    expect(collapsed.querySelector('[data-active-thread="active"]')?.textContent).toContain('Active pin')
    expect(collapsed.querySelector('a[href="/s/working"]')).toBeNull()
    expect(collapsed.querySelector('a[href="/s/idle"]')).toBeNull()
    expect(container.querySelector('a[href="/threads?bot=Bot%20%26%20Co"]')).toBeTruthy()
    const toggle = container.querySelector('[data-bot-threads] button[aria-controls]') as HTMLButtonElement
    act(() => toggle.click())
    expect(container.querySelector('a[href="/s/working"]')).toBeTruthy()
    expect(container.querySelector('a[href="/s/idle"]')).toBeTruthy()
    act(() => toggle.click())
    expect(container.querySelector('a[href="/s/working"]')).toBeNull()
    expect(container.querySelector('a[href="/s/attention"]')).toBeTruthy()
    render('/s/attention')
    expect(container.querySelectorAll('a[href="/s/attention"]')).toHaveLength(1)
    expect(container.querySelector('[data-active-thread="attention"][data-attention-thread="attention"]')).toBeTruthy()
    const badge = container.querySelector('[data-bot-badges] button') as HTMLButtonElement
    act(() => badge.click())
    expect(badge.getAttribute('aria-expanded')).toBe('true')
    act(() => badge.click())
    expect(badge.getAttribute('aria-expanded')).toBe('false')
  })

  test('sidebar filter immediately expands and surfaces matching threads, and Escape clears filter before closing drawer', () => {
    const { bots, sessions, pins } = buildFiftyFiveThreadDataset()
    let drawerEscapes = 0
    const onParentKeyDown = (e: React.KeyboardEvent) => {
      if (e.key === 'Escape') drawerEscapes++
    }

    act(() => {
      root.render(
        <div onKeyDown={onParentKeyDown}>
          <MemoryRouter initialEntries={['/']}>
            <Sidebar bots={bots} sessions={sessions} pins={pins} onChange={() => {}} />
          </MemoryRouter>
        </div>,
      )
    })

    // SessionSearch trigger button (Ctrl/⌘ K modal) remains available.
    expect(container.querySelector('button[aria-label="Search conversations"]')).toBeTruthy()

    const filterInput = container.querySelector('input[aria-label="Filter bots and threads"]') as HTMLInputElement
    expect(filterInput).toBeTruthy()

    setInput(filterInput, 'billing')

    // Only Devbox matches, and its matching thread is immediately expanded & visible.
    const visibleBots = Array.from(container.querySelectorAll('section[data-bot]')).map(el =>
      el.getAttribute('data-bot'),
    )
    expect(visibleBots).toEqual(['Devbox'])
    expect(container.querySelector('#sidebar-threads-Devbox')?.textContent).toContain('Fix billing invoice webhook')
    expect(container.querySelector('#sidebar-threads-Devbox')?.textContent).not.toContain('Devbox background thread 1')

    act(() => (container.querySelector('button[aria-label="Clear sidebar filter"]') as HTMLButtonElement).click())
    expect(filterInput.value).toBe('')
    expect(container.querySelector('#sidebar-threads-Devbox')).toBeNull()
    setInput(filterInput, 'billing')

    // Pressing Escape when filter has text clears the filter and stops propagation so mobile drawer stays open.
    act(() => {
      filterInput.dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    expect(filterInput.value).toBe('')
    expect(drawerEscapes).toBe(0)
    expect(container.querySelectorAll('section[data-bot]')).toHaveLength(4)
    expect(container.querySelector('#sidebar-threads-Devbox')).toBeNull()

    // Pressing Escape when filter is empty bubbles up to allow closing mobile drawer.
    act(() => {
      filterInput.dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    expect(drawerEscapes).toBe(1)
  })

  test('supports light and dark themes cleanly with semantic tokens and reports 55-thread DOM sanity counts', () => {
    const { bots, sessions, pins } = buildFiftyFiveThreadDataset()

    // Light theme (no .dark) and Dark theme (.dark on documentElement)
    for (const theme of ['light', 'dark'] as const) {
      if (theme === 'dark') win.document.documentElement.classList.add('dark')
      else win.document.documentElement.classList.remove('dark')

      act(() => {
        root.render(
          <MemoryRouter initialEntries={['/']}>
            <aside
              id="app-sidebar"
              className="app-sidebar"
              data-open="true"
              role="dialog"
              aria-modal="true"
              aria-label="Navigation menu"
            >
              <Sidebar key={theme} bots={bots} sessions={sessions} pins={pins} onChange={() => {}} />
            </aside>
          </MemoryRouter>,
        )
      })

      const nav = container.querySelector('nav[aria-label="Sidebar"]')!
      expect(nav).toBeTruthy()
      const beforeLinks = container.querySelectorAll('a[href^="/s/"]').length
      // Four main chats, one named chat, one pin, and three attention threads.
      expect(beforeLinks).toBe(9)

      // Expand Devbox (20 threads: 1 waiting, 3 working, 1 review, 15 idle capped at 3 => 8 visible thread links)
      const devboxToggle = container.querySelector(
        'button[aria-controls="sidebar-threads-Devbox"]',
      ) as HTMLButtonElement
      act(() => {
        devboxToggle.click()
      })
      const afterLinks = container.querySelectorAll('a[href^="/s/"]').length
      expect(afterLinks - beforeLinks).toBe(7)
    }
  })
})
