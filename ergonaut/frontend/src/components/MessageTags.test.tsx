import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { act } from 'react'
import type { Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { api, type Bot, type Call, type Message, type MessageTagDef, type Session, type SessionDetail } from '../api'
import { DirectoryContext } from './BotIcon'
import { Sidebar } from './Sidebar'
import { Transcript } from './Transcript'
import { TurnStepper, extractTurns } from './TurnStepper'
import { ComposerVoiceProvider } from './VoiceRecorder'
import { Chat } from '../pages/Chat'

const CATALOG: MessageTagDef[] = [
  {
    slug: 'audiographic',
    label: 'AudioGraphic',
    description: 'Audio visuals',
    icon: '🎵',
    aliases: ['waveform'],
  },
  {
    slug: 'storyboard',
    label: 'Storyboard',
    description: 'Shot lists',
    icon: '🎬',
    aliases: ['shots'],
  },
]

const BOT: Bot = {
  name: 'studio',
  description: 'Studio bot',
  orchestration: false,
  knowledge: false,
  parent: '',
  root_session_id: 'studio-main',
  chats: [{ name: 'main', description: '', session_id: 'studio-main' }],
  message_tags: CATALOG,
  message_tagging_enabled: true,
}

const MAIN_SESSION: Session = {
  id: 'studio-main',
  bot: 'studio',
  title: 'Main',
  role: 'main',
  status: 'active',
  parent_id: null,
  username: 'alice',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  last_activity: '2026-01-01T00:00:00Z',
  message_tagging_enabled: true,
}

let window: Window
let root: Root
let container: HTMLDivElement

const original = {
  session: api.session,
  send: api.send,
  attachments: api.attachments,
  models: api.models,
  pins: api.pins,
  botTags: api.botTags,
  botMessageTags: api.botMessageTags,
  sessionMessageTags: api.sessionMessageTags,
  setMessageTagging: api.setMessageTagging,
  patchMessageTags: api.patchMessageTags,
  removeMessageTag: api.removeMessageTag,
  threads: api.threads,
  unread: api.unread,
  me: api.me,
  bots: api.bots,
  sessions: api.sessions,
  sidebarPins: api.sidebarPins,
}

class FakeEventSource {
  static instances: FakeEventSource[] = []
  constructor(_url: string) {
    FakeEventSource.instances.push(this)
  }
  onmessage: ((event: { data: string }) => void) | null = null
  close() {}
}

function makeCall(id: string, first: number, last: number, text: string): Call {
  return {
    id,
    kind: 'chat_reply',
    status: 'completed',
    request: '',
    response: { text },
    error: '',
    first_sequence: first,
    last_sequence: last,
    model_name: '',
    input_tokens: 0,
    output_tokens: 0,
    turns_used: 1,
    pending_approvals: [],
    tools: [],
    created_at: '2026-01-01T00:00:00Z',
  }
}

function makeHuman(line: number, text: string, tags: string[] = []): Message {
  return {
    line,
    role: 'user',
    timestamp: '2026-01-01T00:00:00Z',
    blocks: [{ type: 'text', text }],
    tags,
  }
}

function makeAssistantReply(line: number, text: string, tags: string[] = []): Message {
  return {
    line,
    role: 'assistant',
    timestamp: '2026-01-01T00:00:05Z',
    blocks: [{ type: 'tool_use', id: `reply-${line}`, name: 'send_reply', input: { text } }],
    tags,
  }
}

function makeToolCallMsg(line: number, id: string, tags: string[] = ['audiographic']): Message {
  return {
    line,
    role: 'assistant',
    timestamp: '2026-01-01T00:00:02Z',
    blocks: [{ type: 'tool_use', id, name: 'render_wave', input: { hz: 60 } }],
    tags,
  }
}

function makeToolResultMsg(line: number, id: string): Message {
  return {
    line,
    role: 'user',
    timestamp: '2026-01-01T00:00:03Z',
    blocks: [{ type: 'tool_result', tool_use_id: id, content: 'ok', is_error: false }],
  }
}

beforeEach(async () => {
  FakeEventSource.instances = []
  window = new Window({ url: 'http://localhost' })
  Object.assign(globalThis, {
    window,
    document: window.document,
    navigator: window.navigator,
    HTMLElement: window.HTMLElement,
    Event: window.Event,
    localStorage: window.localStorage,
    EventSource: FakeEventSource,
    ResizeObserver: class {
      observe() {}
      disconnect() {}
    },
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  window.matchMedia = (() => ({
    matches: false,
    addEventListener() {},
    removeEventListener() {},
  })) as typeof window.matchMedia
  window.HTMLElement.prototype.scrollTo = function () {}
  api.attachments = async () => []
  api.pins = async () => []
  api.models = async () => ({ models: [], default: '', default_engine_type: '' })
  api.botTags = async () => ({ keys: [], raw_hints: [] }) as never
  api.botMessageTags = async () => ({ message_tags: CATALOG, message_tagging_enabled: true })
  api.sessionMessageTags = async () => [
    { ...CATALOG[0], count: 2, last_used: '2026-01-01T00:00:05Z' },
    { ...CATALOG[1], count: 1, last_used: '2026-01-01T00:00:10Z' },
  ]
  api.setMessageTagging = async (_id, enabled) => ({ ...MAIN_SESSION, message_tagging_enabled: enabled })
  api.patchMessageTags = async (id, line, body) => ({
    session_id: id,
    line,
    tags: body.add ?? [],
    entries: [],
  })
  api.removeMessageTag = async (id, line) => ({ session_id: id, line, tags: [], entries: [] })
  api.threads = async () => []
  api.unread = async () => []
  api.me = async () => ({ username: 'alice', email: '', is_superuser: false, bots: [] })
  api.bots = async () => [BOT]
  api.sessions = async () => [MAIN_SESSION]
  api.sidebarPins = async () => ({})
  api.send = async () => ({
    session_id: 'studio-main',
    call_id: null,
    type: null,
    text: '',
    suggestions: [],
    approvals: [],
    error: '',
    queued: true,
  })

  const { createRoot } = await import('react-dom/client')
  container = window.document.createElement('div')
  window.document.body.append(container)
  root = createRoot(container)
})

afterEach(() => {
  act(() => root.unmount())
  Object.assign(api, original)
  window.happyDOM.close()
})

describe('Calm message tagging UX', () => {
  test('Sidebar renders clickable topic pills jumping into main?tag=<slug>', async () => {
    const router = createMemoryRouter(
      [
        {
          path: '*',
          element: (
            <Sidebar
              bots={[BOT]}
              sessions={[MAIN_SESSION]}
              pins={{}}
              me={{ username: 'alice', email: '', is_superuser: false, bots: [] }}
              open={true}
              onClose={() => {}}
              onRefresh={async () => {}}
            />
          ),
        },
      ],
      { initialEntries: ['/s/studio-main'] },
    )
    await act(async () => {
      root.render(<RouterProvider router={router} />)
      await Promise.resolve()
    })

    const strip = container.querySelector('[data-bot-topic-tags="studio"]')
    expect(strip).not.toBeNull()
    const pills = [...strip!.querySelectorAll('button')]
    expect(pills.map(p => p.textContent?.trim())).toEqual(['🎵AudioGraphic', '🎬Storyboard'])

    await act(async () => {
      pills[0].click()
      await Promise.resolve()
    })
    expect(router.state.location.pathname).toBe('/s/studio-main')
    expect(router.state.location.search).toBe('?tag=audiographic')
  })

  test('Transcript renders quiet footer chips on human & final assistant bubbles and never on Worked for Xs', async () => {
    const added: Array<[number, string]> = []
    const removed: Array<[number, string]> = []
    const messages = [
      makeHuman(0, 'Render waveform', ['audiographic']),
      makeToolCallMsg(1, 'tool-1'),
      makeToolResultMsg(2, 'tool-1'),
      makeAssistantReply(3, 'Waveform rendered.', ['audiographic']),
    ]
    const calls = [makeCall('c1', 0, 3, 'Waveform rendered.')]

    await act(async () => {
      root.render(
        <DirectoryContext.Provider value={{ bots: [BOT], sessions: [MAIN_SESSION] }}>
          <RouterProvider
            router={createMemoryRouter(
              [
                {
                  path: '*',
                  element: (
                    <Transcript
                      messages={messages}
                      calls={calls}
                      sessionId="studio-main"
                      messageTags={CATALOG}
                      onAddMessageTag={async (line, slug) => {
                        added.push([line, slug])
                      }}
                      onRemoveMessageTag={async (line, slug) => {
                        removed.push([line, slug])
                      }}
                    />
                  ),
                },
              ],
              { initialEntries: ['/s/studio-main'] },
            )}
          />
        </DirectoryContext.Provider>,
      )
      await Promise.resolve()
    })

    // Collapsed work disclosure row never contains any message-tag strip
    const workDisclosure = container.querySelector('[data-testid="work-disclosure"]')
    expect(workDisclosure).not.toBeNull()
    expect(workDisclosure!.querySelector('[data-message-tags]')).toBeNull()

    // Human message footer + final assistant reply footer render quiet chips
    const strips = [...container.querySelectorAll('[data-message-tags]')]
    expect(strips.map(s => s.getAttribute('data-message-tags'))).toEqual(['0', '3'])
    expect(strips[0].textContent).toContain('AudioGraphic')

    // Click + on assistant footer and choose Storyboard
    const addBtn = strips[1].querySelector('button[aria-label="Add tag to message"]') as HTMLButtonElement
    expect(addBtn).not.toBeNull()
    await act(async () => {
      addBtn.click()
      await Promise.resolve()
    })
    const menuItem = [...container.querySelectorAll('[role="menuitem"]')].find(el =>
      el.textContent?.includes('Storyboard'),
    ) as HTMLButtonElement
    expect(menuItem).toBeDefined()
    await act(async () => {
      menuItem.click()
      await Promise.resolve()
    })
    expect(added).toEqual([[3, 'storyboard']])

    // Remove tag from human message
    const removeBtn = strips[0].querySelector('button[aria-label="Remove tag AudioGraphic"]') as HTMLButtonElement
    expect(removeBtn).not.toBeNull()
    await act(async () => {
      removeBtn.click()
      await Promise.resolve()
    })
    expect(removed).toEqual([[0, 'audiographic']])
  })

  test('TurnStepper filters turns when activeTagScope is set', async () => {
    const messages = [
      makeHuman(0, 'Audio question 1', ['audiographic']),
      makeAssistantReply(1, 'Audio answer 1', ['audiographic']),
      makeHuman(2, 'Shot question', ['storyboard']),
      makeAssistantReply(3, 'Shot answer', ['storyboard']),
      makeHuman(4, 'Audio question 2', ['audiographic']),
      makeAssistantReply(5, 'Audio answer 2', ['audiographic']),
    ]
    expect(extractTurns(messages).length).toBe(3)
    expect(extractTurns(messages, ['audiographic']).map(t => t.line)).toEqual([0, 4])

    const ref = { current: container }
    await act(async () => {
      root.render(<TurnStepper messages={messages} transcriptRef={ref} activeTagScope={['audiographic']} />)
      await Promise.resolve()
    })

    const dots = [...container.querySelectorAll('button')]
    expect(dots.length).toBe(2)
    expect(dots[0].getAttribute('aria-label')).toBe('Turn 1 of 2')
    expect(dots[1].getAttribute('aria-label')).toBe('Turn 2 of 2')
  })

  test('Tag Lens stepper keeps assistant-only matches in separate turns', () => {
    const messages = [
      { ...makeHuman(0, 'Audio question', ['audiographic']) },
      { ...makeAssistantReply(3, 'Audio answer to a different question', ['audiographic']) },
      { ...makeAssistantReply(5, 'Another audio answer', ['audiographic']) },
    ]
    const calls = [makeCall('c1', 0, 1, 'First'), makeCall('c2', 2, 3, 'Second'), makeCall('c3', 4, 5, 'Third')]
    expect(extractTurns(messages, ['audiographic'], calls).map(t => t.line)).toEqual([0, 3, 5])
    expect(extractTurns(messages.slice(1), ['audiographic'], calls).map(t => t.line)).toEqual([3, 5])
  })

  test('Chat Tag Lens bar syncs ?tag=, toggles auto-tagging, and passes active_tag_scope on send', async () => {
    const sessionCalls: Array<string[] | undefined> = []
    const sendCalls: Array<{ text: string; activeTagScope?: string[] }> = []
    const toggled: boolean[] = []

    const initial: SessionDetail = {
      debug_shortcut: false,
      session: MAIN_SESSION,
      messages: [
        makeHuman(0, 'Audio question', ['audiographic']),
        makeAssistantReply(1, 'Audio answer', ['audiographic']),
        makeHuman(2, 'Shot question', ['storyboard']),
        makeAssistantReply(3, 'Shot answer', ['storyboard']),
      ],
      calls: [makeCall('c1', 0, 1, 'Audio answer'), makeCall('c2', 2, 3, 'Shot answer')],
    }

    api.session = async (_id, _before, _limit, tags) => {
      sessionCalls.push(tags)
      return initial
    }
    api.setMessageTagging = async (_id, enabled) => {
      toggled.push(enabled)
      return { ...MAIN_SESSION, message_tagging_enabled: enabled }
    }
    api.send = async (_id, text, _att, _mode, activeTagScope) => {
      sendCalls.push({ text, activeTagScope })
      return {
        session_id: 'studio-main',
        call_id: 'c3',
        type: 'message',
        text: 'Scoped reply',
        suggestions: [],
        approvals: [],
        error: '',
        queued: false,
      }
    }

    const router = createMemoryRouter(
      [
        {
          path: '/s/:id',
          element: (
            <ComposerVoiceProvider>
              <Chat onChange={() => undefined} />
            </ComposerVoiceProvider>
          ),
        },
      ],
      { initialEntries: ['/s/studio-main?tag=audiographic'] },
    )

    await act(async () => {
      root.render(
        <DirectoryContext.Provider value={{ bots: [BOT], sessions: [MAIN_SESSION] }}>
          <RouterProvider router={router} />
        </DirectoryContext.Provider>,
      )
      await Promise.resolve()
    })

    // Tag Lens bar shows Viewing: AudioGraphic × and Auto-tag: ON
    const bar = container.querySelector('[data-testid="tag-lens-bar"]')
    expect(bar).not.toBeNull()
    expect(bar!.textContent).toContain('Viewing:')
    expect(bar!.textContent).toContain('AudioGraphic')
    expect(bar!.textContent).toContain('Auto-tag: ON')
    expect(sessionCalls[0]).toEqual(['audiographic'])

    // Toggle Auto-tag OFF
    const toggleBtn = [...bar!.querySelectorAll('button')].find(b =>
      b.textContent?.includes('Auto-tag:'),
    ) as HTMLButtonElement
    await act(async () => {
      toggleBtn.click()
      await Promise.resolve()
    })
    expect(toggled).toEqual([false])
    expect(toggleBtn.textContent).toContain('Auto-tag: OFF')

    // Send a message while Tag Lens is active -> sends active_tag_scope=['audiographic']
    const textarea = container.querySelector('.chat-composer textarea') as HTMLTextAreaElement
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set
    await act(async () => {
      setter?.call(textarea, 'Add sub-bass glow')
      textarea.dispatchEvent(new window.Event('input', { bubbles: true }) as unknown as Event)
      await new Promise(resolve => setTimeout(resolve, 0))
    })
    await act(async () => {
      textarea.dispatchEvent(
        new window.KeyboardEvent('keydown', {
          key: 'Enter',
          bubbles: true,
          cancelable: true,
        }) as unknown as Event,
      )
      await new Promise(resolve => setTimeout(resolve, 0))
    })
    expect(sendCalls).toEqual([{ text: 'Add sub-bass glow', activeTagScope: ['audiographic'] }])

    // Clear Tag Lens via × button
    const exitBtn = bar!.querySelector('button[aria-label="Exit Tag Lens AudioGraphic"]') as HTMLButtonElement
    expect(exitBtn).not.toBeNull()
    await act(async () => {
      exitBtn.click()
      await Promise.resolve()
    })
    expect(router.state.location.search).toBe('')
  })

  test('Chat refreshes topic counts and auto-tag state when existing messages change over SSE', async () => {
    const human = makeHuman(0, 'Waveform')
    api.session = async () => ({ session: MAIN_SESSION, messages: [human], calls: [], debug_shortcut: false })
    let count = 0
    api.sessionMessageTags = async () => [{ ...CATALOG[0], count, last_used: null }]
    const router = createMemoryRouter(
      [
        {
          path: '/s/:id',
          element: (
            <ComposerVoiceProvider>
              <Chat onChange={() => undefined} />
            </ComposerVoiceProvider>
          ),
        },
      ],
      { initialEntries: ['/s/studio-main'] },
    )
    await act(async () => {
      root.render(
        <DirectoryContext.Provider value={{ bots: [BOT], sessions: [MAIN_SESSION] }}>
          <RouterProvider router={router} />
        </DirectoryContext.Provider>,
      )
      await Promise.resolve()
    })
    const bar = () => container.querySelector('[data-testid="tag-lens-bar"]')!
    expect(bar().textContent).toContain('Auto-tag: ON')
    expect(bar().textContent).not.toContain('(1)')
    count = 1
    await act(async () => {
      FakeEventSource.instances.at(-1)!.onmessage!({
        data: JSON.stringify({
          messages: [{ ...human, tags: ['audiographic'] }],
          calls: [],
          message_tagging_enabled: false,
        }),
      })
      await Promise.resolve()
    })
    expect(bar().textContent).toContain('(1)')
    expect(bar().textContent).toContain('Auto-tag: OFF')
    expect(container.querySelector('[data-message-tags="0"]')?.textContent).toContain('AudioGraphic')
  })
})
