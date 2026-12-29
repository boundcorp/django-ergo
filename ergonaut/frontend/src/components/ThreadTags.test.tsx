import { afterEach, beforeEach, describe, expect, mock, test } from 'bun:test'
import { act } from 'react'
import type { Root } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { Window } from 'happy-dom'
import { MemoryRouter } from 'react-router-dom'
import type { Bot, Session, TagHints, User } from '../api'
import { api } from '../api'
import { FullRow, SlimRow } from './ThreadList'
import { InlineTagEditor, TagChips, TagFilterControl, buildTagSuggestions } from './ThreadTags'
import { Sessions } from '../pages/Sessions'
import { ThreadsPage } from '../pages/ThreadsPage'

function makeSession(id: string, overrides: Partial<Session> = {}): Session {
  return {
    id,
    title: `Thread ${id}`,
    bot: 'helper',
    role: 'thread',
    status: 'active',
    parent_id: null,
    username: 'demo',
    created_at: '2026-10-12T10:00:00Z',
    updated_at: '2026-10-12T10:00:00Z',
    tags: [],
    ...overrides,
  }
}

const bot: Bot = {
  name: 'helper',
  description: 'A helpful bot',
  orchestration: true,
  knowledge: false,
  parent: '',
  root_session_id: null,
}

const user: User = {
  id: '1',
  username: 'demo',
  email: 'demo@example.com',
  first_name: 'Demo',
  last_name: '',
}

const hints: TagHints = {
  strict: false,
  keys: [
    {
      key: 'kind',
      description: 'Work kind',
      exclusive: true,
      open: null,
      values: [
        { value: 'fix', description: 'Bug fix' },
        { value: 'feature', description: 'Feature' },
      ],
    },
    { key: 'urgent', description: 'Urgent', exclusive: false, open: null, values: [] },
  ],
}

let win: Window
let root: Root
let container: HTMLDivElement
const origSessions = api.sessions
const origBotTags = api.botTags

beforeEach(async () => {
  win = new Window({ url: 'http://localhost' })
  Object.assign(globalThis, {
    window: win,
    document: win.document,
    navigator: win.navigator,
    HTMLElement: win.HTMLElement,
    HTMLInputElement: win.HTMLInputElement,
    Event: win.Event,
    KeyboardEvent: win.KeyboardEvent,
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  const { createRoot } = await import('react-dom/client')
  container = win.document.createElement('div')
  win.document.body.append(container)
  root = createRoot(container)
})

afterEach(() => {
  act(() => root.unmount())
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

describe('TagChips & row rendering', () => {
  test('caps visible chips with +N overflow and renders in SlimRow & FullRow', () => {
    const html = renderToStaticMarkup(<TagChips tags={['a:1', 'b:2', 'c:3', 'd:4']} max={2} />)
    expect(html).toContain('>a:1<')
    expect(html).toContain('>b:2<')
    expect(html).not.toContain('>c:3<')
    expect(html).toContain('>+2<')

    const tagged = makeSession('s1', { tags: ['project:storytime', 'kind:fix', 'urgent'] })
    const slimHtml = renderToStaticMarkup(
      <MemoryRouter>
        <SlimRow session={tagged} />
      </MemoryRouter>,
    )
    expect(slimHtml).toContain('>project:storytime<')
    expect(slimHtml).toContain('>kind:fix<')
    expect(slimHtml).toContain('+1')

    const fullHtml = renderToStaticMarkup(
      <MemoryRouter>
        <FullRow session={tagged} />
      </MemoryRouter>,
    )
    expect(fullHtml).toContain('>project:storytime<')
    expect(fullHtml).toContain('>kind:fix<')
    expect(fullHtml).toContain('>urgent<')
  })
})

describe('TagFilterControl & filtered pages', () => {
  test('adds free-form filter expressions, exposes wildcard/key suggestions, and removes pills', () => {
    const changes: string[][] = []
    act(() => {
      root.render(
        <TagFilterControl value={[]} suggestions={buildTagSuggestions(hints)} onChange={next => changes.push(next)} />,
      )
    })
    const input = container.querySelector('input[aria-label="Filter by tag"]') as HTMLInputElement
    expect(input).toBeTruthy()
    expect(container.innerHTML).toContain('kind:*')
    expect(container.innerHTML).toContain('kind:fix')

    setInput(input, '-kind:ops')
    const form = container.querySelector('form')!
    act(() => {
      form.dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }))
    })
    expect(changes).toEqual([['-kind:ops']])
  })

  test('wires ThreadsPage and Sessions tag filters into GET /sessions?tag=...', async () => {
    const calls: unknown[] = []
    api.sessions = mock(async params => {
      calls.push(params)
      return [makeSession('filtered', { tags: ['project:storytime'] })]
    }) as typeof api.sessions
    api.botTags = mock(async () => hints) as typeof api.botTags

    act(() => {
      root.render(
        <MemoryRouter initialEntries={['/threads?tag=project:storytime']}>
          <ThreadsPage
            user={user}
            bots={[bot]}
            sessions={[makeSession('base', { tags: ['other:1'] })]}
            pins={{}}
            state="ready"
            onChange={async () => {}}
          />
        </MemoryRouter>,
      )
    })
    await act(async () => {
      await new Promise(r => setTimeout(r, 30))
    })
    expect(calls.some(c => JSON.stringify(c).includes('project:storytime'))).toBe(true)
    expect(container.textContent).toContain('Thread filtered')
    expect(container.textContent).toContain('project:storytime')

    act(() => {
      root.render(
        <MemoryRouter>
          <Sessions bots={[bot]} />
        </MemoryRouter>,
      )
    })
    const sessionsInput = container.querySelector('input[aria-label="Filter by tag"]') as HTMLInputElement
    expect(sessionsInput).toBeTruthy()
    setInput(sessionsInput, 'kind:*')
    act(() => {
      sessionsInput.closest('form')!.dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }))
    })
    await act(async () => {
      await new Promise(r => setTimeout(r, 300))
    })
    expect(calls.some(c => JSON.stringify(c).includes('kind:*'))).toBe(true)
  })

  test('ignores stale async api.sessions responses on ThreadsPage', async () => {
    const deferreds: Array<{ resolve: (rows: Session[]) => void }> = []
    api.sessions = mock(
      () =>
        new Promise<Session[]>(resolve => {
          deferreds.push({ resolve })
        }),
    ) as typeof api.sessions
    api.botTags = mock(async () => hints) as typeof api.botTags

    act(() => {
      root.render(
        <MemoryRouter initialEntries={['/threads?tag=first']}>
          <ThreadsPage
            user={user}
            bots={[bot]}
            sessions={[makeSession('base', { tags: ['other:1'] })]}
            pins={{}}
            state="ready"
            onChange={async () => {}}
          />
        </MemoryRouter>,
      )
    })
    expect(deferreds).toHaveLength(1)

    const input = container.querySelector('input[aria-label="Filter by tag"]') as HTMLInputElement
    setInput(input, 'second')
    act(() => {
      input.closest('form')!.dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }))
    })
    expect(deferreds).toHaveLength(2)

    await act(async () => {
      deferreds[1].resolve([makeSession('newer', { tags: ['second'] })])
    })
    expect(container.textContent).toContain('Thread newer')

    await act(async () => {
      deferreds[0].resolve([makeSession('stale', { tags: ['first'] })])
    })
    expect(container.textContent).toContain('Thread newer')
    expect(container.textContent).not.toContain('Thread stale')

    // Clearing all tags invalidates any in-flight request.
    setInput(input, 'third')
    act(() => {
      input.closest('form')!.dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }))
    })
    expect(deferreds).toHaveLength(3)

    const removeButtons = Array.from(container.querySelectorAll('button[aria-label^="Remove tag filter "]'))
    for (const btn of removeButtons) {
      act(() => {
        ;(btn as HTMLButtonElement).click()
      })
    }
    expect(container.textContent).toContain('Thread base')

    await act(async () => {
      deferreds[2].resolve([makeSession('stale-after-clear', { tags: ['third'] })])
    })
    expect(container.textContent).toContain('Thread base')
    expect(container.textContent).not.toContain('Thread stale-after-clear')
  })
})

describe('InlineTagEditor (Chat)', () => {
  test('renders removable chips, accepts ad-hoc tags via + tag input, and exposes hints', async () => {
    const calls: unknown[] = []
    act(() => {
      root.render(
        <InlineTagEditor
          tags={['project:storytime']}
          hints={hints}
          onPatch={async body => {
            calls.push(body)
          }}
        />,
      )
    })
    expect(container.textContent).toContain('project:storytime')
    const removeBtn = container.querySelector('button[aria-label="Remove tag project:storytime"]') as HTMLButtonElement
    await act(async () => {
      removeBtn.click()
    })
    expect(calls[0]).toEqual({ remove: ['project:storytime'] })

    const plusBtn = Array.from(container.querySelectorAll('button')).find(b => b.textContent?.includes('+ tag'))!
    act(() => {
      plusBtn.click()
    })
    const input = container.querySelector('input[aria-label="Add thread tag"]') as HTMLInputElement
    expect(input).toBeTruthy()
    expect(container.innerHTML).toContain('kind:fix')

    setInput(input, 'custom:ad-hoc')
    await act(async () => {
      input.closest('form')!.dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }))
    })
    expect(calls[1]).toEqual({ add: ['custom:ad-hoc'] })
  })
})
