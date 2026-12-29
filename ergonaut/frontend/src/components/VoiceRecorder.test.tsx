import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { act } from 'react'
import type { Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import { api, type User } from '../api'
import { createMemoryRouter, Outlet, RouterProvider } from 'react-router-dom'
import { NewThread } from '../pages/NewThread'
import { Chat } from '../pages/Chat'
import { ComposerVoiceProvider, useComposerAccount, VoiceRecorder } from './VoiceRecorder'

let win: Window
let root: Root
let container: HTMLDivElement
let stopped: number
let requested: number
let instances: FakeRecorder[]
let speechInstances: FakeSpeechRecognition[]
let supportedTypes: string[]
let actualType: string | undefined
const original = {
  config: api.voiceConfig,
  me: api.me,
  transcribe: api.transcribeVoice,
  openRoot: api.openRoot,
  models: api.models,
  newThread: api.newThread,
  send: api.send,
  session: api.session,
  attachments: api.attachments,
  pins: api.pins,
  realtimeVoiceConfig: api.realtimeVoiceConfig,
  realtimeVoiceSessions: api.realtimeVoiceSessions,
  sessionUsage: api.sessionUsage,
}

class FakeRecorder {
  state: 'recording' | 'inactive' = 'inactive'
  mimeType: string
  ondataavailable: ((event: { data: Blob }) => void) | null = null
  onstop: (() => void) | null = null
  onerror: (() => void) | null = null
  static isTypeSupported(type: string) {
    return supportedTypes.includes(type)
  }
  constructor(_stream: MediaStream, options: MediaRecorderOptions) {
    this.mimeType = actualType ?? options.mimeType ?? ''
    instances.push(this)
  }
  start() {
    this.state = 'recording'
  }
  stop() {
    this.state = 'inactive'
    this.ondataavailable?.({ data: new Blob(['audio'], { type: this.mimeType }) })
    this.onstop?.()
  }
}

type FakeSpeechResult = { isFinal: boolean; 0: { transcript: string } }
class FakeSpeechRecognition {
  continuous = false
  interimResults = false
  lang = ''
  started = false
  stopped = false
  aborted = false
  onresult: ((event: { results: FakeSpeechResult[] }) => void) | null = null
  onerror: ((event: { error: string }) => void) | null = null
  onend: (() => void) | null = null
  constructor() {
    speechInstances.push(this)
  }
  start() {
    this.started = true
  }
  stop() {
    this.stopped = true
    this.onend?.()
  }
  abort() {
    this.aborted = true
    this.onend?.()
  }
  emit(results: { text: string; isFinal?: boolean }[]) {
    this.onresult?.({
      results: results.map(item => ({
        isFinal: Boolean(item.isFinal),
        0: { transcript: item.text },
      })),
    })
  }
}

function installSpeechRecognition(kind: 'SpeechRecognition' | 'webkitSpeechRecognition' = 'SpeechRecognition') {
  Object.defineProperty(win, kind, { configurable: true, value: FakeSpeechRecognition })
}

function button(label: string) {
  const found = [...container.querySelectorAll('button')].find(
    el => el.getAttribute('aria-label')?.startsWith(label) || el.textContent === label,
  )
  if (!found) throw new Error(`Missing button ${label}`)
  return found
}
async function click(label: string) {
  await act(async () => {
    button(label).click()
    await Promise.resolve()
  })
}
async function mount(onText = (_text: string) => {}, sessionId = 'thread') {
  await act(async () => {
    root.render(<VoiceRecorder key={sessionId} sessionId={sessionId} disabled={false} onText={onText} />)
    await Promise.resolve()
  })
}

const session = {
  id: 'thread',
  bot: 'example',
  title: 'Thread',
  role: 'thread',
  parent_id: null,
  status: 'active',
  username: '',
  created_at: '2026-11-13T12:00:00Z',
  updated_at: '2026-11-13T12:00:00Z',
}
const queuedTurn = {
  session_id: 'thread',
  call_id: null,
  type: null,
  text: '',
  suggestions: [],
  approvals: [],
  error: '',
  queued: true,
}

function AccountLayout({ accountId }: { accountId: string | null }) {
  useComposerAccount(accountId)
  return <Outlet />
}

async function mountConsumer(kind: 'chat' | 'new-thread', draft = 'existing ', accountId: string | null = null) {
  win.localStorage.setItem(`ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`, draft)
  api.openRoot = async () => ({ ...session, id: 'main', role: 'main' })
  api.models = async () => ({ models: [], default: '', default_engine_type: '' })
  api.session = async id => ({ session: { ...session, id }, messages: [], calls: [] })
  api.attachments = async () => []
  api.pins = async () => []
  api.newThread = async () => session
  const router = createMemoryRouter(
    [
      {
        element: (
          <ComposerVoiceProvider>
            <AccountLayout accountId={accountId} />
          </ComposerVoiceProvider>
        ),
        children: [
          { path: '/bots/:name/new-thread', element: <NewThread onChange={() => {}} userId="user" /> },
          { path: '/s/:id', element: kind === 'chat' ? <Chat onChange={() => {}} /> : <p>Created</p> },
          { path: '/away', element: <p>Away</p> },
        ],
      },
    ],
    { initialEntries: [kind === 'chat' ? '/s/thread' : '/bots/example/new-thread'] },
  )
  await act(async () => {
    root.render(<RouterProvider router={router} />)
    await Promise.resolve()
    await Promise.resolve()
  })
  const input = composerInput()
  input.setSelectionRange(input.value.length, input.value.length)
  return { router, input }
}

function composerInput() {
  // Chat also mounts an illustration textarea inside its closed dialog.
  const input = container.querySelector<HTMLTextAreaElement>(
    'textarea[aria-label="Message"], textarea[aria-label="First message"]',
  )
  if (!input) throw new Error('Missing message composer')
  return input
}

function editDraft(input: HTMLTextAreaElement, value: string, caret = value.length) {
  const setter = Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value')!.set!
  act(() => {
    setter.call(input, value)
    input.setSelectionRange(caret, caret)
    input.dispatchEvent(new win.Event('input', { bubbles: true }))
    input.dispatchEvent(new win.Event('change', { bubbles: true }))
  })
  input.setSelectionRange(caret, caret)
}

async function submitForm(input: HTMLTextAreaElement) {
  await act(async () => {
    input.closest('form')!.dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }))
    await Promise.resolve()
  })
}

beforeEach(async () => {
  win = new Window({ url: 'https://localhost' })
  Object.defineProperty(win, 'isSecureContext', { configurable: true, value: true })
  stopped = 0
  requested = 0
  instances = []
  speechInstances = []
  supportedTypes = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4']
  actualType = undefined
  Object.assign(globalThis, {
    window: win,
    document: win.document,
    navigator: win.navigator,
    HTMLElement: win.HTMLElement,
    Event: win.Event,
    localStorage: win.localStorage,
    requestAnimationFrame: (callback: FrameRequestCallback) => win.requestAnimationFrame(callback),
    MediaRecorder: FakeRecorder,
    IS_REACT_ACT_ENVIRONMENT: true,
    EventSource: class {
      close() {}
    },
    ResizeObserver: class {
      observe() {}
      disconnect() {}
    },
  })
  Object.defineProperty(win.navigator, 'mediaDevices', {
    configurable: true,
    value: {
      getUserMedia: async () => {
        requested++
        return { getTracks: () => [{ stop: () => stopped++ }] }
      },
    },
  })
  win.matchMedia = (() => ({
    matches: false,
    addEventListener() {},
    removeEventListener() {},
  })) as typeof win.matchMedia
  win.HTMLElement.prototype.scrollTo = function () {}
  api.me = async () => ({ id: 'user-id', username: 'user', email: '', first_name: '', last_name: '' })
  api.send = async () => queuedTurn
  api.voiceConfig = async () => ({ enabled: true, max_duration: 60 })
  api.transcribeVoice = async () => ({ text: 'spoken words' })
  api.realtimeVoiceConfig = async () => ({ enabled: false })
  api.realtimeVoiceSessions = async () => []
  api.sessionUsage = async () => ({
    until: '2026-11-13T12:00:00Z',
    hours: [],
    thread_tokens: 0,
    agent_tokens: 0,
    agent_usage_complete: false,
    agent_usage_coverage: {
      status: 'partial',
      excluded: ['orca', 'native_session', 'legacy'],
      collection: 'periodic',
      zero_is_conclusive: false,
    },
  })
  // React DOM must initialize after the test document exists.
  const { createRoot } = await import('react-dom/client')
  container = win.document.createElement('div')
  win.document.body.append(container)
  root = createRoot(container)
})
afterEach(() => {
  act(() => root.unmount())
  api.me = original.me
  api.voiceConfig = original.config
  api.openRoot = original.openRoot
  api.models = original.models
  api.transcribeVoice = original.transcribe
  api.newThread = original.newThread
  api.send = original.send
  api.session = original.session
  api.attachments = original.attachments
  api.pins = original.pins
  api.realtimeVoiceConfig = original.realtimeVoiceConfig
  api.realtimeVoiceSessions = original.realtimeVoiceSessions
  api.sessionUsage = original.sessionUsage
})

for (const kind of ['chat', 'new-thread'] as const) {
  describe(`${kind} voice composer`, () => {
    for (const [draft, speech, expected] of [
      ['https://example.com/message/123', 'spoken words', 'https://example.com/message/123 spoken words'],
      ['', 'spoken words', 'spoken words'],
      ['existing ', 'spoken words', 'existing spoken words'],
      ['existing\n', 'spoken words', 'existing\nspoken words'],
      ['existing', ' spoken words', 'existing spoken words'],
      ['existing', '', 'existing'],
    ]) {
      test(`inserts transcription at the draft boundary: ${JSON.stringify([draft, speech])}`, async () => {
        api.transcribeVoice = async () => ({ text: speech })
        const { input } = await mountConsumer(kind, draft)
        await click('Record voice message')
        await click('Stop recording')
        expect(input.value).toBe(expected)
      })
    }

    test('separates repeated transcriptions', async () => {
      const { input } = await mountConsumer(kind, '')
      await click('Record voice message')
      await click('Stop recording')
      await click('Record voice message')
      await click('Stop recording')
      expect(input.value).toBe('spoken words spoken words')
    })

    test('Stop waits for final speech and only updates the editable draft', async () => {
      const pending = Promise.withResolvers<{ text: string }>()
      api.transcribeVoice = () => pending.promise
      const sent: string[] = []
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { input } = await mountConsumer(kind)
      await click('Record voice message')
      await click('Stop recording')
      expect(stopped).toBe(1)
      expect(input.value).toBe('existing ')
      editDraft(input, 'edited while waiting ')
      await act(async () => {
        pending.resolve({ text: 'final speech' })
        await Promise.resolve()
      })
      expect(input.value).toBe('edited while waiting final speech')
      expect(sent).toEqual([])
      expect(input.disabled).toBe(false)
    })

    for (const action of ['stop', 'send'] as const) {
      test(`${action} preserves selected draft text changed while transcription is pending`, async () => {
        const pending = Promise.withResolvers<{ text: string }>()
        api.transcribeVoice = () => pending.promise
        const sent: string[] = []
        api.send = async (_id, text) => {
          sent.push(text)
          return queuedTurn
        }
        const { input } = await mountConsumer(kind)
        await click('Record voice message')
        if (action === 'stop') await click('Stop recording')
        else await submitForm(input)
        editDraft(input, 'before selected after')
        input.setSelectionRange(7, 15)
        await act(async () => {
          pending.resolve({ text: 'spoken ' })
          await Promise.resolve()
          await Promise.resolve()
        })
        if (action === 'stop') {
          expect(input.value).toBe('before selected after spoken ')
          expect(sent).toEqual([])
        } else expect(sent).toEqual(['before selected after spoken '])
      })
    }

    test('Send stops recording, awaits final speech and serializes duplicate click, Enter and reentrant send', async () => {
      const pending = Promise.withResolvers<{ text: string }>()
      api.transcribeVoice = () => pending.promise
      const sent: string[] = []
      let created = 0
      const { input } = await mountConsumer(kind, '')
      api.newThread = async () => {
        created++
        return session
      }
      api.send = async (_id, text) => {
        sent.push(text)
        input.closest('form')!.dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }))
        return queuedTurn
      }
      await click('Record voice message')
      expect(button('Send').disabled).toBe(false)
      await act(async () => {
        button('Send').click()
        button('Send').click()
        input.dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
        await Promise.resolve()
      })
      expect(stopped).toBe(1)
      expect(sent).toEqual([])
      editDraft(input, 'typed meanwhile ')
      await act(async () => {
        pending.resolve({ text: 'final speech' })
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(sent).toEqual(['typed meanwhile final speech'])
      expect(created).toBe(kind === 'new-thread' ? 1 : 0)
    })

    test('Send during Stop processing uses the same finalization and latest draft', async () => {
      const pending = Promise.withResolvers<{ text: string }>()
      let uploads = 0
      api.transcribeVoice = () => {
        uploads++
        return pending.promise
      }
      const sent: string[] = []
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { input } = await mountConsumer(kind)
      await click('Record voice message')
      const stop = button('Stop recording')
      await act(async () => {
        stop.click()
        stop.click()
        await Promise.resolve()
      })
      await submitForm(input)
      await submitForm(input)
      editDraft(input, 'latest editable draft ')
      expect(sent).toEqual([])
      await act(async () => {
        pending.resolve({ text: 'complete speech' })
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(uploads).toBe(1)
      expect(sent).toEqual(['latest editable draft complete speech'])
    })

    test('failed transcription retains audio and retry resumes the original Send once', async () => {
      let uploads = 0
      const blobs: Blob[] = []
      api.transcribeVoice = async (_id, blob) => {
        blobs.push(blob)
        if (++uploads === 1) throw new Error('Offline. Retry transcription or download the recording.')
        return { text: 'recovered speech' }
      }
      const sent: string[] = []
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { input, router } = await mountConsumer(kind)
      await click('Record voice message')
      await submitForm(input)
      expect(input.value).toBe('existing ')
      expect(sent).toEqual([])
      expect(button('Download recording')).toBeTruthy()
      await act(async () => {
        await router.navigate('/away')
      })
      expect(container.textContent).toContain('Away')
      await act(async () => {
        await router.navigate(kind === 'chat' ? '/s/thread' : '/bots/example/new-thread')
      })
      const returned = composerInput()
      expect(returned.value).toBe('existing ')
      await submitForm(returned)
      expect(sent).toEqual([])
      expect(uploads).toBe(1)
      editDraft(returned, 'draft retained ')
      await click('Retry')
      expect(blobs[1]).toBe(blobs[0])
      expect(requested).toBe(1)
      expect(sent).toEqual(['draft retained recovered speech'])
    })

    test('cancel invalidates an awaiting Send and permits a later explicit text send', async () => {
      const pending = Promise.withResolvers<{ text: string }>()
      api.transcribeVoice = () => pending.promise
      const sent: string[] = []
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { input } = await mountConsumer(kind)
      await click('Record voice message')
      await submitForm(input)
      await click('Cancel')
      await act(async () => {
        pending.resolve({ text: 'discarded speech' })
        await Promise.resolve()
      })
      expect(input.value).toBe('existing ')
      expect(sent).toEqual([])
      await submitForm(input)
      expect(sent).toEqual(['existing '])
    })

    test('recording survives navigation away and can be stopped on return', async () => {
      const sent: string[] = []
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { router } = await mountConsumer(kind)
      await click('Record voice message')
      await act(async () => {
        await router.navigate('/away')
      })
      expect(container.textContent).toContain('Away')
      expect(stopped).toBe(0)
      await act(async () => {
        await router.navigate(kind === 'chat' ? '/s/thread' : '/bots/example/new-thread')
      })
      await click('Stop recording')
      expect(stopped).toBe(1)
      expect(requested).toBe(1)
      expect(composerInput().value).toBe('existing spoken words')
      expect(sent).toEqual([])
    })

    test('navigation to another conversation does not interrupt or redirect a pending voice send', async () => {
      const pending = Promise.withResolvers<{ text: string }>()
      let uploads = 0
      api.transcribeVoice = () => {
        uploads++
        return pending.promise
      }
      const sent: { id: string; text: string }[] = []
      let created = 0
      const { router, input } = await mountConsumer(kind)
      api.newThread = async () => {
        created++
        return session
      }
      api.send = async (id, text) => {
        sent.push({ id, text })
        return queuedTurn
      }
      const other = kind === 'chat' ? '/s/other' : '/bots/other/new-thread'
      const otherKey = `ergonaut.draft.${kind === 'chat' ? 'other' : 'new-thread.other'}`
      win.localStorage.setItem(otherKey, 'other draft')
      await click('Record voice message')
      await submitForm(input)
      await act(async () => {
        await router.navigate(other)
      })
      expect(composerInput().value).toBe('other draft')
      expect(sent).toEqual([])
      await act(async () => {
        pending.resolve({ text: 'old route speech' })
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(uploads).toBe(1)
      expect(sent).toEqual([{ id: 'thread', text: 'existing old route speech' }])
      expect(created).toBe(kind === 'new-thread' ? 1 : 0)
      expect(composerInput().value).toBe('other draft')
      expect(win.localStorage.getItem(otherKey)).toBe('other draft')
    })

    if (kind === 'new-thread')
      test('a background send does not leave another bot composer busy', async () => {
        const transcription = Promise.withResolvers<{ text: string }>()
        api.transcribeVoice = () => transcription.promise
        const created: string[] = []
        const { router, input } = await mountConsumer(kind)
        api.newThread = async bot => {
          created.push(bot)
          return { ...session, id: `${bot}-thread` }
        }
        await click('Record voice message')
        await submitForm(input)
        await act(async () => {
          await router.navigate('/bots/other/new-thread')
        })
        await act(async () => {
          transcription.resolve({ text: 'speech' })
          await Promise.resolve()
          await Promise.resolve()
        })
        expect(created).toEqual(['example'])
        const other = composerInput()
        editDraft(other, 'other message')
        await submitForm(other)
        expect(created).toEqual(['example', 'other'])
      })

    test('acknowledgment clears only the originating draft after navigation', async () => {
      const response = Promise.withResolvers<typeof queuedTurn>()
      const calls: string[] = []
      api.send = async (id, text) => {
        calls.push(`${id}:${text}`)
        return response.promise
      }
      const { router, input } = await mountConsumer(kind)
      const originKey = `ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`
      const otherKey = `ergonaut.draft.${kind === 'chat' ? 'other' : 'new-thread.other'}`
      const other = kind === 'chat' ? '/s/other' : '/bots/other/new-thread'
      win.localStorage.setItem(otherKey, 'other draft')
      await click('Record voice message')
      await submitForm(input)
      expect(calls).toEqual(['thread:existing spoken words'])
      expect(win.localStorage.getItem(originKey)).toBe('existing spoken words')
      await act(async () => {
        await router.navigate(other)
      })
      expect(composerInput().value).toBe('other draft')
      editDraft(composerInput(), 'other edited draft')
      expect(win.localStorage.getItem(originKey)).toBe('existing spoken words')
      await act(async () => {
        response.resolve(queuedTurn)
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(calls).toEqual(['thread:existing spoken words'])
      expect(win.localStorage.getItem(originKey)).toBe(null)
      expect(composerInput().value).toBe('other edited draft')
      expect(win.localStorage.getItem(otherKey)).toBe('other edited draft')
    })

    test('a failed background send retains the transcript and warns on return', async () => {
      const response = Promise.withResolvers<typeof queuedTurn>()
      const calls: { id: string; text: string }[] = []
      api.send = (id, text) => {
        calls.push({ id, text })
        return response.promise
      }
      const { router, input } = await mountConsumer(kind)
      const originKey = `ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`
      await click('Record voice message')
      await submitForm(input)
      await act(async () => {
        await router.navigate('/away')
      })
      await act(async () => {
        response.reject(new Error('Offline'))
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(calls).toEqual([{ id: 'thread', text: 'existing spoken words' }])
      expect(win.localStorage.getItem(originKey)).toBe('existing spoken words')
      await act(async () => {
        await router.navigate(kind === 'chat' ? '/s/thread' : '/bots/example/new-thread')
      })
      expect(composerInput().value).toBe('existing spoken words')
      expect(container.textContent).toContain('Send may have succeeded')
      expect(calls).toHaveLength(1)
    })

    test('failed post-transcription identity check retains Send until the original account is restored', async () => {
      const user = { id: 'user-id', username: 'user', email: '', first_name: '', last_name: '' }
      let checks = 0
      let restored = false
      api.me = async () => {
        checks++
        return checks === 1 || restored ? user : { ...user, id: 'another-user' }
      }
      const sent: { id: string; text: string }[] = []
      api.send = async (id, text) => {
        sent.push({ id, text })
        return queuedTurn
      }
      const { input, router } = await mountConsumer(kind, 'existing ', user.id)
      await click('Record voice message')
      await submitForm(input)
      expect(checks).toBeGreaterThanOrEqual(2)
      expect(sent).toEqual([])
      expect(input.value).toBe('existing spoken words')
      expect(container.textContent).toContain('Restore the original account')
      await act(async () => {
        await router.navigate('/away')
      })
      restored = true
      await click('Retry send')
      expect(sent).toEqual([{ id: 'thread', text: 'existing spoken words' }])
      expect(win.localStorage.getItem(`ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`)).toBe(null)
    })

    test('cancelling during the delivery identity check prevents the pending Send', async () => {
      const user = { id: 'user-id', username: 'user', email: '', first_name: '', last_name: '' }
      const identity = Promise.withResolvers<User>()
      let checks = 0
      const sent: string[] = []
      api.me = () => {
        checks++
        return checks === 1 ? Promise.resolve(user) : identity.promise
      }
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { input } = await mountConsumer(kind, 'existing ', 'user-id')
      await click('Record voice message')
      await submitForm(input)
      expect(checks).toBe(2)
      expect(input.value).toBe('existing spoken words')
      await click('Cancel send')
      await act(async () => {
        identity.resolve(user)
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(sent).toEqual([])
      expect(input.value).toBe('existing spoken words')
    })

    if (kind === 'chat')
      test('a failed message request retains the transcript and warns of an ambiguous send', async () => {
        const attempts: string[] = []
        api.send = async (_id, text) => {
          attempts.push(text)
          if (attempts.length === 1) throw new Error('Offline')
          return queuedTurn
        }
        const { input } = await mountConsumer(kind)
        await click('Record voice message')
        await submitForm(input)
        expect(input.value).toBe('existing spoken words')
        expect(win.localStorage.getItem('ergonaut.draft.thread')).toBe('existing spoken words')
        expect(container.textContent).toContain('Send may have succeeded; check the conversation before retrying.')
        expect(attempts).toEqual(['existing spoken words'])
        await submitForm(input)
        expect(attempts).toEqual(['existing spoken words', 'existing spoken words'])
        expect(input.value).toBe('')
        expect(win.localStorage.getItem('ergonaut.draft.thread')).toBe(null)
      })
    if (kind === 'new-thread')
      test('an ambiguous first send preserves the draft and links to the created conversation', async () => {
        api.send = async () => {
          throw new Error('Offline')
        }
        const { input } = await mountConsumer(kind)
        await click('Record voice message')
        await submitForm(input)
        expect(input.value).toBe('existing spoken words')
        expect(win.localStorage.getItem('ergonaut.draft.new-thread.example')).toBe('existing spoken words')
        expect(container.textContent).toContain('Send may have succeeded')
        expect(container.querySelector('a[href="/s/thread"]')?.textContent).toBe('Check conversation')
      })

    test('ordinary text Send remains on the normal consumer handler', async () => {
      const sent: string[] = []
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { input } = await mountConsumer(kind, 'text only')
      await submitForm(input)
      expect(sent).toEqual(['text only'])
      expect(requested).toBe(0)
    })
  })
}

describe('voice recorder', () => {
  test('new thread inserts dictated text at the selection and keeps it as a draft', async () => {
    win.localStorage.setItem('ergonaut.draft.new-thread.example', 'before replace after')
    api.openRoot = async () => ({
      id: 'main',
      bot: 'example',
      title: '',
      role: 'main',
      parent_id: null,
      status: '',
      username: '',
      created_at: '',
      updated_at: '',
    })
    api.models = async () => ({ models: [], default: '', default_engine_type: '' })
    let session = ''
    api.transcribeVoice = async id => {
      session = id
      return { text: 'spoken' }
    }
    const router = createMemoryRouter(
      [
        {
          element: (
            <ComposerVoiceProvider>
              <Outlet />
            </ComposerVoiceProvider>
          ),
          children: [{ path: '/bots/:name/new-thread', element: <NewThread onChange={() => {}} userId="user" /> }],
        },
      ],
      { initialEntries: ['/bots/example/new-thread'] },
    )
    await act(async () => {
      root.render(<RouterProvider router={router} />)
      await Promise.resolve()
      await Promise.resolve()
    })
    const input = composerInput()
    input.setSelectionRange(7, 14)
    await click('Record voice message')
    await click('Stop recording')
    expect(session).toBe('main')
    expect(input.value).toBe('before spoken replace after')
    expect(win.localStorage.getItem('ergonaut.draft.new-thread.example')).toBe('before spoken replace after')
    expect(router.state.location.pathname).toBe('/bots/example/new-thread')
  })

  test('requests permission only on click and inserts the transcription after stopping', async () => {
    let result = ''
    await mount(text => {
      result = text
    })
    expect(requested).toBe(0)
    expect(button('Record voice message').getAttribute('aria-label')).toContain('audio sent to OpenAI')
    expect(button('Record voice message').title).toContain('OpenAI')
    await click('Record voice message')
    expect(requested).toBe(1)
    expect(container.querySelector('[aria-live]')?.textContent).toContain('Recording')
    expect(button('Stop recording').title).toBe('Stop recording')
    expect(button('Cancel').title).toBe('Cancel')
    await click('Stop recording')
    expect(stopped).toBe(1)
    expect(result).toBe('spoken words')
  })

  test('prefers supported WebM over an Ogg browser default', async () => {
    let uploaded: Blob | undefined
    api.transcribeVoice = async (_id, blob) => {
      uploaded = blob
      return { text: 'ok' }
    }
    await mount()
    await click('Record voice message')
    expect(instances[0].mimeType).toBe('audio/webm;codecs=opus')
    await click('Stop recording')
    expect(uploaded?.type).toBe('audio/webm;codecs=opus')
  })

  test('falls back to supported MP4 when WebM is unavailable', async () => {
    supportedTypes = ['audio/mp4']
    let uploaded: Blob | undefined
    api.transcribeVoice = async (_id, blob) => {
      uploaded = blob
      return { text: 'ok' }
    }
    await mount()
    await click('Record voice message')
    await click('Stop recording')
    expect(uploaded?.type).toBe('audio/mp4')
  })

  test('disables recording when only Ogg is supported', async () => {
    supportedTypes = ['audio/ogg']
    await mount()
    expect(button('Record voice message').disabled).toBe(true)
    expect(button('Record voice message').title).toContain('compatible browser')
    expect(requested).toBe(0)
  })

  test('does not upload if the recorder returns an unsupported format', async () => {
    actualType = 'audio/ogg'
    let calls = 0
    api.transcribeVoice = async () => {
      calls++
      return { text: 'ok' }
    }
    await mount()
    await click('Record voice message')
    await click('Stop recording')
    expect(calls).toBe(0)
    expect(stopped).toBe(1)
    expect(container.textContent).toContain('unsupported audio format')
    expect(button('Download recording')).toBeTruthy()
    expect([...container.querySelectorAll('button')].some(el => el.getAttribute('aria-label') === 'Retry')).toBe(false)
    expect(win.document.activeElement).toBe(button('Dismiss'))
  })

  test('downloads an unsupported Ogg recording with the correct extension', async () => {
    actualType = 'audio/ogg'
    let filename = ''
    const originalClick = win.HTMLAnchorElement.prototype.click
    const originalCreate = URL.createObjectURL
    const originalRevoke = URL.revokeObjectURL
    win.HTMLAnchorElement.prototype.click = function () {
      filename = this.download
    }
    URL.createObjectURL = () => 'blob:recording'
    URL.revokeObjectURL = () => {}
    try {
      await mount()
      await click('Record voice message')
      await click('Stop recording')
      await click('Download recording')
      expect(filename).toBe('recording.ogg')
    } finally {
      win.HTMLAnchorElement.prototype.click = originalClick
      URL.createObjectURL = originalCreate
      URL.revokeObjectURL = originalRevoke
    }
  })

  test('offers a new recording rather than uploading empty audio', async () => {
    let calls = 0
    api.transcribeVoice = async () => {
      calls++
      return { text: 'ok' }
    }
    await mount()
    await click('Record voice message')
    await act(async () => {
      instances[0].state = 'inactive'
      instances[0].onstop?.()
    })
    expect(calls).toBe(0)
    expect(container.textContent).toContain('No audio was captured')
    await click('Retry')
    expect(requested).toBe(2)
  })

  test('escape discards recording and stops tracks without upload', async () => {
    let calls = 0
    api.transcribeVoice = async () => {
      calls++
      return { text: '' }
    }
    await mount()
    await click('Record voice message')
    await act(async () => {
      win.dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Escape' }))
    })
    expect(stopped).toBe(1)
    expect(calls).toBe(0)
    expect(button('Record voice message')).toBeTruthy()
  })

  test('cancel while permission is pending disposes a subsequently granted stream', async () => {
    const { promise, resolve } = Promise.withResolvers<unknown>()
    Object.defineProperty(win.navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: () => promise } })
    await mount()
    await click('Record voice message')
    await click('Cancel')
    await act(async () => {
      resolve({ getTracks: () => [{ stop: () => stopped++ }] })
      await Promise.resolve()
    })
    expect(stopped).toBe(1)
    expect(instances).toHaveLength(0)
  })

  test('cancel aborts processing and ignores a late response', async () => {
    let signal: AbortSignal | undefined
    const { promise, resolve } = Promise.withResolvers<{ text: string }>()
    let result = ''
    api.transcribeVoice = async (_id, _blob, s) => {
      signal = s
      return promise
    }
    await mount(text => {
      result = text
    })
    await click('Record voice message')
    await click('Stop recording')
    expect(container.querySelector('[aria-live]')?.textContent).toContain('Transcribing audio with OpenAI')
    await click('Cancel')
    expect(signal?.aborted).toBe(true)
    await act(async () => {
      resolve({ text: 'late' })
      await Promise.resolve()
    })
    expect(result).toBe('')
  })

  test('retries failed upload without rerecording', async () => {
    let calls = 0
    api.transcribeVoice = async () => {
      calls++
      if (calls === 1) throw new Error('Rate limited')
      return { text: 'ok' }
    }
    let result = ''
    await mount(text => {
      result = text
    })
    await click('Record voice message')
    await click('Stop recording')
    expect(container.querySelector('[aria-live]')?.textContent).toContain('Rate limited')
    expect(container.querySelector('[role="img"]')?.getAttribute('title')).toBe('Rate limited')
    expect(button('Retry').title).toBe('Retry')
    expect(button('Download recording')).toBeTruthy()
    expect(button('Dismiss').title).toBe('Dismiss')
    await click('Retry')
    expect(result).toBe('ok')
    expect(requested).toBe(1)
  })

  test('dismisses microphone permission errors', async () => {
    Object.defineProperty(win.navigator, 'mediaDevices', {
      configurable: true,
      value: {
        getUserMedia: async () => {
          throw Object.assign(new Error('denied'), { name: 'NotAllowedError' })
        },
      },
    })
    await mount()
    await click('Record voice message')
    expect(container.textContent).toContain('Microphone access was denied')
    await click('Dismiss')
    expect(button('Record voice message')).toBeTruthy()
  })

  test('continues past the configured duration and uploads all captured chunks', async () => {
    api.voiceConfig = async () => ({ enabled: true, max_duration: 0.01 })
    let uploaded: Blob | undefined
    api.transcribeVoice = async (_id, blob) => {
      uploaded = blob
      return { text: 'ok' }
    }
    await mount()
    const originalNow = Date.now
    try {
      Date.now = () => 0
      await click('Record voice message')
      instances[0].ondataavailable?.({ data: new Blob(['first']) })
      Date.now = () => 31 * 60 * 1000
      const { promise, resolve } = Promise.withResolvers<void>()
      setTimeout(resolve, 300)
      await act(async () => {
        await promise
      })
      expect(container.textContent).toContain('31:00')
    } finally {
      Date.now = originalNow
    }
    expect(stopped).toBe(0)
    await click('Stop recording')
    expect(await uploaded?.text()).toBe('firstaudio')
  })

  test('recorder errors retain final data for retry and download', async () => {
    let uploaded: Blob | undefined
    api.transcribeVoice = async (_id, blob) => {
      uploaded = blob
      return { text: 'ok' }
    }
    await mount()
    await click('Record voice message')
    const active = instances[0]
    active.ondataavailable?.({ data: new Blob(['first']) })
    await act(async () => {
      active.state = 'inactive'
      active.onerror?.()
      active.ondataavailable?.({ data: new Blob(['final']) })
      active.onstop?.()
    })
    expect(button('Download recording')).toBeTruthy()
    expect(uploaded).toBeUndefined()
    await click('Retry')
    expect(await uploaded?.text()).toBe('firstfinal')
  })

  test('acquires, reacquires and releases a screen wake lock', async () => {
    let releases = 0
    let requests = 0
    let releaseListener: (() => void) | undefined
    Object.defineProperty(win.navigator, 'wakeLock', {
      configurable: true,
      value: {
        request: async () => {
          requests++
          return {
            addEventListener: (_type: string, listener: () => void) => {
              releaseListener = listener
            },
            release: async () => {
              releases++
            },
          }
        },
      },
    })
    Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'visible' })
    await mount()
    await click('Record voice message')
    expect(requests).toBe(1)
    await act(async () => {
      releaseListener?.()
      win.document.dispatchEvent(new win.Event('visibilitychange'))
      await Promise.resolve()
    })
    expect(requests).toBe(2)
    await click('Stop recording')
    expect(releases).toBe(1)
  })

  test('retries a pending wake lock rejected after returning to the tab', async () => {
    let requests = 0
    const pending = Promise.withResolvers<never>()
    Object.defineProperty(win.navigator, 'wakeLock', {
      configurable: true,
      value: {
        request: () => {
          requests++
          return requests === 1
            ? pending.promise
            : Promise.resolve({ addEventListener: () => {}, release: async () => {} })
        },
      },
    })
    Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'visible' })
    await mount()
    await click('Record voice message')
    await act(async () => {
      Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'hidden' })
      win.document.dispatchEvent(new win.Event('visibilitychange'))
      Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'visible' })
      win.document.dispatchEvent(new win.Event('visibilitychange'))
      pending.reject(new Error('hidden'))
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(requests).toBe(2)
  })

  test('reacquires when the previous wake lock releases after the tab becomes visible', async () => {
    let requests = 0
    let releaseListener: (() => void) | undefined
    Object.defineProperty(win.navigator, 'wakeLock', {
      configurable: true,
      value: {
        request: async () => {
          requests++
          return {
            addEventListener: (_type: string, listener: () => void) => {
              releaseListener = listener
            },
            release: async () => {},
          }
        },
      },
    })
    Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'visible' })
    await mount()
    await click('Record voice message')
    await act(async () => {
      Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'hidden' })
      win.document.dispatchEvent(new win.Event('visibilitychange'))
      Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'visible' })
      win.document.dispatchEvent(new win.Event('visibilitychange'))
      releaseListener?.()
      await Promise.resolve()
    })
    expect(requests).toBe(2)
  })

  test('recording works when wake lock is rejected', async () => {
    Object.defineProperty(win.navigator, 'wakeLock', {
      configurable: true,
      value: {
        request: async () => {
          throw new Error('not available')
        },
      },
    })
    Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'visible' })
    await mount()
    await click('Record voice message')
    await click('Stop recording')
    expect(stopped).toBe(1)
  })

  test('releases a wake lock granted after cancellation', async () => {
    let releases = 0
    const { promise, resolve } = Promise.withResolvers<{
      release: () => Promise<void>
      addEventListener: () => void
    }>()
    Object.defineProperty(win.navigator, 'wakeLock', { configurable: true, value: { request: () => promise } })
    Object.defineProperty(win.document, 'visibilityState', { configurable: true, value: 'visible' })
    await mount()
    await click('Record voice message')
    await click('Cancel')
    await act(async () => {
      resolve({
        release: async () => {
          releases++
        },
        addEventListener: () => {},
      })
      await promise
    })
    expect(releases).toBe(1)
  })

  test('hides controls if configuration cannot be loaded', async () => {
    api.voiceConfig = async () => {
      throw new Error('unavailable')
    }
    await mount()
    expect(container.querySelector('button')).toBeNull()
  })

  test('explains missing browser recording support', async () => {
    Object.defineProperty(win.navigator, 'mediaDevices', { configurable: true, value: undefined })
    await mount()
    expect(button('Record voice message').title).toContain('compatible browser')
    expect(requested).toBe(0)
  })

  test('voice API uses session credentials, CSRF and multipart audio', async () => {
    const originalFetch = globalThis.fetch
    const requests: { url: string; options: RequestInit }[] = []
    win.document.cookie = 'csrftoken=token123'
    globalThis.fetch = (async (url: string | URL | Request, options?: RequestInit) => {
      requests.push({ url: String(url), options: options ?? {} })
      return new Response(
        JSON.stringify(requests.length === 1 ? { enabled: true, max_duration: 60 } : { text: 'hello' }),
        {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        },
      )
    }) as typeof fetch
    try {
      await original.config('thread')
      await original.transcribe('thread', new Blob(['audio'], { type: 'audio/webm' }), new AbortController().signal)
      expect(requests[0].url).toBe('/api/sessions/thread/voice')
      expect(requests[0].options.credentials).toBe('same-origin')
      expect(requests[1].url).toBe('/api/sessions/thread/voice')
      expect(requests[1].options.credentials).toBe('same-origin')
      expect((requests[1].options.headers as Record<string, string>)['X-CSRFToken']).toBe('token123')
      expect((requests[1].options.body as FormData).get('audio')).toBeTruthy()
      expect((requests[1].options.body as FormData).has('context_scope')).toBe(false)
      await original.transcribe('main', new Blob(['audio']), new AbortController().signal, { contextScope: 'bot_only' })
      expect((requests[2].options.body as FormData).get('context_scope')).toBe('bot_only')
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  test('pagehide does not discard captured audio', async () => {
    let uploaded: Blob | undefined
    api.transcribeVoice = async (_id, blob) => {
      uploaded = blob
      return { text: 'ok' }
    }
    await mount()
    await click('Record voice message')
    instances[0].ondataavailable?.({ data: new Blob(['before sleep']) })
    await act(async () => win.dispatchEvent(new win.Event('pagehide')))
    expect(stopped).toBe(0)
    await click('Stop recording')
    expect(await uploaded?.text()).toBe('before sleepaudio')
  })

  test('session changes stop active tracks and disabled configuration hides controls', async () => {
    await mount()
    await click('Record voice message')
    api.voiceConfig = async () => ({ enabled: false, max_duration: 60 })
    await mount(undefined, 'other')
    expect(stopped).toBe(1)
    expect(container.querySelector('button')).toBeNull()
  })
})

describe('live muted-grey dictation preview', () => {
  for (const kind of ['chat', 'new-thread'] as const) {
    test(`${kind} streams muted-grey inline preview at cursor and Stop replaces only preview with second pass`, async () => {
      installSpeechRecognition('webkitSpeechRecognition')
      const pending = Promise.withResolvers<{ text: string }>()
      api.transcribeVoice = () => pending.promise
      const { input } = await mountConsumer(kind, 'retire  only')
      input.setSelectionRange(7, 7)
      await click('Record voice message')

      expect(speechInstances).toHaveLength(1)
      expect(speechInstances[0].continuous).toBe(true)
      expect(speechInstances[0].interimResults).toBe(true)
      expect(speechInstances[0].started).toBe(true)
      expect(button('Stop recording').className).toContain('text-red-500')

      await act(async () => {
        speechInstances[0].emit([{ text: 'A', isFinal: false }])
      })
      let overlay = container.querySelector('[data-dictation-overlay="true"]')!
      expect(overlay).toBeTruthy()
      expect(input.className).toContain('composer-dictation-masked')
      expect(overlay.querySelector('[data-dictation-committed="true"]')?.textContent).toBe('retire ')
      expect(overlay.querySelector('[data-dictation-preview="true"]')?.className).toContain('text-muted')
      expect(overlay.querySelector('[data-dictation-preview="true"]')?.textContent).toBe('A')
      expect(overlay.querySelector('[data-dictation-suffix="true"]')?.textContent).toBe(' only')
      // Native editing coordinates match the mirror; persisted draft stays clean.
      expect(input.value).toBe('retire A only')
      expect(overlay.textContent).toBe(input.value)
      expect(win.localStorage.getItem(`ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`)).toBe(
        'retire  only',
      )

      await act(async () => {
        speechInstances[0].emit([
          { text: 'A', isFinal: true },
          { text: 'and B', isFinal: false },
        ])
      })
      expect(overlay.querySelector('[data-dictation-preview="true"]')?.textContent).toBe('A and B')

      await click('Stop recording')
      expect(speechInstances[0].stopped).toBe(true)
      expect(stopped).toBe(1)
      // Grey preview stays visible while waiting for gpt-transcribe second pass.
      expect(container.querySelector('[data-dictation-preview="true"]')?.textContent).toBe('A and B')

      await act(async () => {
        pending.resolve({ text: 'A, B' })
        await Promise.resolve()
      })
      expect(input.value).toBe('retire A, B only')
      expect(container.querySelector('[data-dictation-overlay="true"]')).toBeNull()
      expect(input.className).not.toContain('composer-dictation-masked')
    })

    test(`${kind} Send while recording stops both, awaits second pass, replaces grey preview, and submits once`, async () => {
      installSpeechRecognition('SpeechRecognition')
      const pending = Promise.withResolvers<{ text: string }>()
      api.transcribeVoice = () => pending.promise
      const sent: string[] = []
      api.send = async (_id, text) => {
        sent.push(text)
        return queuedTurn
      }
      const { input } = await mountConsumer(kind, 'retire A')
      await click('Record voice message')
      await act(async () => {
        speechInstances[0].emit([{ text: 'and B only', isFinal: true }])
      })
      expect(container.querySelector('[data-dictation-preview="true"]')?.textContent).toBe(' and B only')

      await act(async () => {
        button('Send').click()
        button('Send').click()
        await Promise.resolve()
      })
      expect(speechInstances[0].stopped).toBe(true)
      expect(stopped).toBe(1)
      expect(sent).toEqual([])

      await act(async () => {
        pending.resolve({ text: 'and B only' })
        await Promise.resolve()
        await Promise.resolve()
      })
      expect(sent).toEqual(['retire A and B only'])
      expect(container.querySelector('[data-dictation-overlay="true"]')).toBeNull()
    })
  }

  test('SpeechRecognition auto-restart preserves accumulated preview while MediaRecorder stays active', async () => {
    installSpeechRecognition('SpeechRecognition')
    const { input } = await mountConsumer('chat', 'prefix')
    await click('Record voice message')
    await act(async () => {
      speechInstances[0].emit([{ text: 'first chunk', isFinal: true }])
      speechInstances[0].onend?.()
    })
    expect(speechInstances).toHaveLength(2)
    expect(speechInstances[1].started).toBe(true)
    expect(stopped).toBe(0)
    await act(async () => {
      speechInstances[1].emit([{ text: 'second chunk', isFinal: false }])
    })
    expect(container.querySelector('[data-dictation-preview="true"]')?.textContent).toBe(' first chunk second chunk')
    await click('Stop recording')
    expect(input.value).toBe('prefix spoken words')
  })

  test('SpeechRecognition constructor/start/runtime errors never break MediaRecorder capture', async () => {
    class BrokenSpeechRecognition {
      onresult = null
      onerror: ((event: { error: string }) => void) | null = null
      onend: (() => void) | null = null
      start() {
        throw new Error('speech service unavailable')
      }
      stop() {}
    }
    Object.defineProperty(win, 'SpeechRecognition', { configurable: true, value: BrokenSpeechRecognition })
    const { input } = await mountConsumer('chat', 'typed ')
    await click('Record voice message')
    expect(stopped).toBe(0)
    expect(container.querySelector('[role="alert"]')).toBeNull()
    await click('Stop recording')
    expect(input.value).toBe('typed spoken words')

    // Also verify runtime onerror ('not-allowed') leaves MediaRecorder intact.
    installSpeechRecognition('SpeechRecognition')
    await click('Record voice message')
    await act(async () => {
      speechInstances[0].onerror?.({ error: 'not-allowed' })
      speechInstances[0].onend?.()
    })
    expect(speechInstances).toHaveLength(1)
    expect(stopped).toBe(1)
    expect(container.querySelector('[role="alert"]')).toBeNull()
    await click('Stop recording')
    expect(stopped).toBe(2)
    expect(input.value).toBe('typed spoken words spoken words')
  })

  test('transcription error retains typed text and Dismiss/Cancel clears grey preview and aborts SpeechRecognition', async () => {
    installSpeechRecognition('SpeechRecognition')
    api.transcribeVoice = async () => {
      throw new Error('Network error')
    }
    const { input } = await mountConsumer('chat', 'keep this ')
    await click('Record voice message')
    await act(async () => {
      speechInstances[0].emit([{ text: 'live words', isFinal: false }])
    })
    await click('Stop recording')
    expect(input.value).toBe('keep this ')
    expect(container.textContent).toContain('Network error')
    await click('Dismiss')
    expect(input.value).toBe('keep this ')
    expect(container.querySelector('[data-dictation-overlay="true"]')).toBeNull()

    // Cancel while recording aborts SpeechRecognition and clears preview.
    await click('Record voice message')
    await act(async () => {
      speechInstances[1].emit([{ text: 'discarded live', isFinal: false }])
    })
    expect(container.querySelector('[data-dictation-preview="true"]')?.textContent).toBe('discarded live')
    await click('Cancel')
    expect(speechInstances[1].aborted).toBe(true)
    expect(input.value).toBe('keep this ')
    expect(container.querySelector('[data-dictation-overlay="true"]')).toBeNull()
  })

  test('session change and unmount clean up SpeechRecognition and MediaRecorder', async () => {
    installSpeechRecognition('SpeechRecognition')
    await mount(undefined, 'session-a')
    await click('Record voice message')
    expect(speechInstances).toHaveLength(1)
    await mount(undefined, 'session-b')
    expect(speechInstances[0].aborted).toBe(true)
    expect(stopped).toBe(1)

    await click('Record voice message')
    expect(speechInstances).toHaveLength(2)
    act(() => root.unmount())
    expect(speechInstances[1].aborted).toBe(true)
    expect(stopped).toBe(2)
  })
})

for (const kind of ['chat', 'new-thread'] as const) {
  describe(`${kind} unified dictation coordinates`, () => {
    test('finalization retains the preview anchor after the caret moves', async () => {
      installSpeechRecognition()
      const pending = Promise.withResolvers<{ text: string }>()
      api.transcribeVoice = () => pending.promise
      const { input } = await mountConsumer(kind, 'hello world')
      input.setSelectionRange(6, 6)
      await click('Record voice message')
      await act(async () => speechInstances[0].emit([{ text: 'preview' }]))
      expect(input.value).toBe('hello preview world')
      expect(container.querySelector('[data-dictation-overlay]')?.textContent).toBe(input.value)
      await click('Stop recording')
      input.setSelectionRange(0, 0)
      await act(async () => {
        pending.resolve({ text: 'spoken' })
        await Promise.resolve()
      })
      expect(input.value).toBe('hello spoken world')
    })

    for (const [next, expected] of [
      ['Xhello preview world', 'Xhello spoken world'],
      ['hello preview world!', 'hello spoken world!'],
      ['hello typed world', 'hello typed spoken world'],
      ['hello previe world', 'hello spoken world'],
      ['hetypedrld', 'hetyped spoken rld'],
      ['herld', 'he spoken rld'],
    ]) {
      test(`edits around or across preview: ${next}`, async () => {
        installSpeechRecognition()
        const { input } = await mountConsumer(kind, 'hello world')
        api.transcribeVoice = async () => ({ text: 'spoken' })
        input.setSelectionRange(6, 6)
        await click('Record voice message')
        await act(async () => speechInstances[0].emit([{ text: 'preview' }]))
        editDraft(input, next)
        expect(container.querySelector('[data-dictation-overlay]')?.textContent).toBe(input.value)
        const saved = win.localStorage.getItem(`ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`)!
        expect(saved).not.toContain('preview')
        await click('Stop recording')
        expect(input.value).toBe(expected)
      })
    }

    test('preview updates preserve selections before, inside and after the span and mirror scroll', async () => {
      installSpeechRecognition()
      const { input } = await mountConsumer(kind, 'hello world')
      input.setSelectionRange(6, 6)
      await click('Record voice message')
      await act(async () => speechInstances[0].emit([{ text: 'one' }]))
      input.focus()
      input.setSelectionRange(1, 3)
      await act(async () => speechInstances[0].emit([{ text: 'longer' }]))
      expect([input.selectionStart, input.selectionEnd]).toEqual([1, 3])
      input.setSelectionRange(14, 17)
      await act(async () => speechInstances[0].emit([{ text: 'short' }]))
      expect([input.selectionStart, input.selectionEnd]).toEqual([13, 16])
      input.setSelectionRange(8, 8)
      await act(async () => speechInstances[0].emit([{ text: 'expanded' }]))
      expect(input.selectionStart).toBe(15)
      const mirror = container.querySelector<HTMLElement>('[data-dictation-overlay]')!
      input.scrollTop = 42
      act(() => input.dispatchEvent(new win.Event('scroll')))
      expect(mirror.scrollTop).toBe(42)
      Object.defineProperty(mirror, 'scrollHeight', { configurable: true, value: 900 })
      Object.defineProperty(mirror, 'clientHeight', { configurable: true, value: 100 })
      Object.defineProperty(input, 'scrollHeight', { configurable: true, value: 320 })
      await act(async () => speechInstances[0].emit([{ text: 'expanded again' }]))
      expect(input.style.height).toBe(kind === 'chat' ? '200px' : '240px')
      expect(mirror.scrollTop).toBe(input.scrollTop)
      expect(mirror.textContent).toBe(input.value)
    })

    test('empty draft preview hides the native placeholder and is never persisted', async () => {
      installSpeechRecognition()
      const { input } = await mountConsumer(kind, '')
      await click('Record voice message')
      await act(async () => speechInstances[0].emit([{ text: 'spoken' }]))
      expect(input.value).toBe('spoken')
      expect(input.placeholder).toBe('')
      expect(input.className).toContain('composer-dictation-masked')
      expect(
        win.localStorage.getItem(`ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`) || '',
      ).toBe('')
      await click('Cancel')
      expect(input.value).toBe('')
      expect(input.placeholder.length).toBeGreaterThan(0)
    })

    for (const suffix of ['world', ', world']) {
      test(`preview and final separators before ${suffix}`, async () => {
        installSpeechRecognition()
        const { input } = await mountConsumer(kind, 'hello ' + suffix)
        api.transcribeVoice = async () => ({ text: 'spoken' })
        input.setSelectionRange(6, 6)
        await click('Record voice message')
        await act(async () => speechInstances[0].emit([{ text: 'spoken' }]))
        const expected = suffix === 'world' ? 'hello spoken world' : 'hello spoken, world'
        expect(input.value).toBe(expected)
        expect(container.querySelector('[data-dictation-overlay]')?.textContent).toBe(expected)
        await click('Stop recording')
        expect(input.value).toBe(expected)
      })
    }
  })
}

test('new-thread transcription narrows main-session context to bot-only', async () => {
  let options: unknown
  let sessionId = ''
  api.transcribeVoice = async (id, _audio, _signal, value) => {
    sessionId = id
    options = value
    return { text: 'spoken' }
  }
  await mountConsumer('new-thread', '')
  await click('Record voice message')
  await click('Stop recording')
  expect(sessionId).toBe('main')
  expect(options).toEqual({ contextScope: 'bot_only' })
})

test('dark and light masked placeholders are transparent', async () => {
  const css = await Bun.file(new URL('../index.css', import.meta.url)).text()
  expect(css).toMatch(
    /\.composer-dictation-masked::placeholder,\s*\.dark \.composer-dictation-masked::placeholder\s*\{\s*color: transparent !important;\s*opacity: 0 !important;/,
  )
})

for (const kind of ['chat', 'new-thread'] as const) {
  for (const [draft, anchor, next, caret, expected] of [
    ['hello world', 6, 'hello world!', 12, 'hello spoken world!'],
    ['hello world', 6, 'Xhello world', 1, 'Xhello spoken world'],
    ['hello world', 6, 'held', 2, 'he spoken ld'],
    ['aaaa', 2, 'aaaaa', 1, 'aaa spoken aa'],
    ['aaaa', 2, 'aaa', 0, 'a spoken aa'],
  ] as const) {
    test(`${kind} pending transcript tracks committed edit at ${caret}: ${next}`, async () => {
      const pending = Promise.withResolvers<{ text: string }>()
      api.transcribeVoice = () => pending.promise
      const { input } = await mountConsumer(kind, draft)
      input.setSelectionRange(anchor, anchor)
      await click('Record voice message')
      await click('Stop recording')
      editDraft(input, next, caret)
      input.setSelectionRange(0, 0)
      await act(async () => {
        pending.resolve({ text: 'spoken' })
        await Promise.resolve()
      })
      expect(input.value).toBe(expected)
    })
  }
}

for (const kind of ['chat', 'new-thread'] as const) {
  test(`${kind} typing at preview boundary preserves the caret when a separator appears`, async () => {
    installSpeechRecognition()
    const { input } = await mountConsumer(kind, '')
    await click('Record voice message')
    await act(async () => speechInstances[0].emit([{ text: 'preview' }]))
    input.focus()
    const setter = Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value')!.set!
    act(() => {
      setter.call(input, 'Xpreview')
      input.setSelectionRange(1, 1)
      input.dispatchEvent(new win.Event('input', { bubbles: true }))
      input.dispatchEvent(new win.Event('change', { bubbles: true }))
    })
    expect(input.value).toBe('X preview')
    expect(input.selectionStart).toBe(1)
    expect(container.querySelector('[data-dictation-overlay]')?.textContent).toBe(input.value)
    await click('Stop recording')
    expect(input.value).toBe('X spoken words')
  })

  test(`${kind} interim preview updates keep caret at span.start while typing`, async () => {
    installSpeechRecognition()
    api.transcribeVoice = async () => ({ text: 'spoken' })
    const { input } = await mountConsumer(kind, '')
    await click('Record voice message')
    await act(async () => speechInstances[0].emit([{ text: 'preview' }]))
    input.focus()
    const setter = Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value')!.set!
    act(() => {
      input.setSelectionRange(0, 0)
      input.dispatchEvent(new win.Event('beforeinput', { bubbles: true }))
      setter.call(input, 'Ppreview')
      input.setSelectionRange(1, 1)
      input.dispatchEvent(new win.Event('input', { bubbles: true }))
      input.dispatchEvent(new win.Event('change', { bubbles: true }))
    })
    expect(input.value).toBe('P preview')
    expect(input.selectionStart).toBe(1)

    await act(async () => speechInstances[0].emit([{ text: 'preview more' }]))
    expect(input.value).toBe('P preview more')
    expect(input.selectionStart).toBe(1)

    act(() => {
      const pos = input.selectionStart
      input.dispatchEvent(new win.Event('beforeinput', { bubbles: true }))
      setter.call(input, input.value.slice(0, pos) + 'refix' + input.value.slice(pos))
      input.setSelectionRange(pos + 5, pos + 5)
      input.dispatchEvent(new win.Event('input', { bubbles: true }))
      input.dispatchEvent(new win.Event('change', { bubbles: true }))
    })
    expect(input.value).toBe('Prefix preview more')

    await click('Stop recording')
    expect(input.value).toBe('Prefix spoken')
  })

  test(`${kind} beforeinput preserves pasted characters when suffix overlaps preview`, async () => {
    installSpeechRecognition()
    api.transcribeVoice = async () => ({ text: 'spoken' })
    const { input } = await mountConsumer(kind, 'hello world')
    const draftKey = `ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`
    input.setSelectionRange(6, 6)
    await click('Record voice message')
    await act(async () => speechInstances[0].emit([{ text: 'preview' }]))
    expect(input.value).toBe('hello preview world')

    input.focus()
    const setter = Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value')!.set!
    act(() => {
      input.setSelectionRange(0, 8)
      input.dispatchEvent(new win.Event('beforeinput', { bubbles: true }))
      setter.call(input, 'bareview world')
      input.setSelectionRange(3, 3)
      input.dispatchEvent(new win.Event('input', { bubbles: true }))
      input.dispatchEvent(new win.Event('change', { bubbles: true }))
    })
    expect(win.localStorage.getItem(draftKey)).toBe('barworld')
    expect(input.value).toBe('bar preview world')
    expect(input.selectionStart).toBe(3)

    await click('Stop recording')
    expect(input.value).toBe('bar spoken world')
  })

  test(`${kind} beforeinput preserves typed prefix character when replacing preview`, async () => {
    installSpeechRecognition()
    api.transcribeVoice = async () => ({ text: 'spoken' })
    const { input } = await mountConsumer(kind, 'hello world')
    const draftKey = `ergonaut.draft.${kind === 'chat' ? 'thread' : 'new-thread.example'}`
    input.setSelectionRange(6, 6)
    await click('Record voice message')
    await act(async () => speechInstances[0].emit([{ text: 'preview' }]))
    expect(input.value).toBe('hello preview world')

    input.focus()
    const setter = Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value')!.set!
    act(() => {
      input.setSelectionRange(6, 13)
      input.dispatchEvent(new win.Event('beforeinput', { bubbles: true }))
      setter.call(input, 'hello p world')
      input.setSelectionRange(7, 7)
      input.dispatchEvent(new win.Event('input', { bubbles: true }))
      input.dispatchEvent(new win.Event('change', { bubbles: true }))
    })
    expect(win.localStorage.getItem(draftKey)).toBe('hello pworld')
    expect(input.value).toBe('hello p preview world')
    expect(input.selectionStart).toBe(7)

    await click('Stop recording')
    expect(input.value).toBe('hello p spoken world')
  })

  test(`${kind} rapid typing across preview has no stale requestAnimationFrame caret yank`, async () => {
    installSpeechRecognition()
    const { input } = await mountConsumer(kind, 'hello world')
    input.setSelectionRange(6, 6)
    await click('Record voice message')
    await act(async () => speechInstances[0].emit([{ text: 'preview' }]))
    input.focus()
    const setter = Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value')!.set!
    act(() => {
      input.setSelectionRange(6, 13)
      input.dispatchEvent(new win.Event('beforeinput', { bubbles: true }))
      setter.call(input, 'hello A world')
      input.setSelectionRange(7, 7)
      input.dispatchEvent(new win.Event('input', { bubbles: true }))
      input.dispatchEvent(new win.Event('change', { bubbles: true }))
    })
    expect(input.value).toBe('hello A preview world')
    expect(input.selectionStart).toBe(7)

    act(() => {
      input.setSelectionRange(7, 7)
      input.dispatchEvent(new win.Event('beforeinput', { bubbles: true }))
      setter.call(input, 'hello AB preview world')
      input.setSelectionRange(8, 8)
      input.dispatchEvent(new win.Event('input', { bubbles: true }))
      input.dispatchEvent(new win.Event('change', { bubbles: true }))
    })
    expect(input.selectionStart).toBe(8)

    await act(async () => {
      await new Promise<void>(resolve => win.requestAnimationFrame(() => resolve()))
    })
    expect(input.selectionStart).toBe(8)
    expect(input.value).toBe('hello AB preview world')
  })
}

test('chat recomputes textarea height when final transcript matches preview verbatim', async () => {
  installSpeechRecognition()
  const pending = Promise.withResolvers<{ text: string }>()
  api.transcribeVoice = () => pending.promise
  const { input } = await mountConsumer('chat', '')
  Object.defineProperty(input, 'scrollHeight', {
    configurable: true,
    get: () => (input.value ? 120 : 24),
  })

  await click('Record voice message')
  const multiline = 'line one\nline two\nline three'
  await act(async () => speechInstances[0].emit([{ text: multiline }]))
  expect(input.value).toBe(multiline)
  expect(input.style.height).toBe('120px')

  await click('Stop recording')
  await act(async () => {
    pending.resolve({ text: multiline })
    await Promise.resolve()
  })
  expect(input.value).toBe(multiline)
  expect(container.querySelector('[data-dictation-overlay="true"]')).toBeNull()
  expect(input.style.height).toBe('120px')
})
