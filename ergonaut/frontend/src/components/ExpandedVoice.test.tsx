import { afterEach, beforeEach, expect, test } from 'bun:test'
import { act } from 'react'
import type { Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import { api } from '../api'
import { ExpandedVoice } from './ExpandedVoice'

let win: Window, root: Root, container: HTMLDivElement, engine: FakeSpeech, tracksStopped: number
let recorders: FakeRecorder[]
const original = {
  me: api.me,
  preferences: api.voicePreferences,
  save: api.saveVoicePreferences,
  classify: api.classifyVoicePhrase,
  transcribe: api.transcribeVoice,
}
const prefs = { corrective_pass_enabled: true, hotwords: [{ phrase: 'send it', action: 'send' as const }] }
class FakeRecorder {
  state = 'inactive'
  segment = `audio-${recorders.length + 1}`
  mimeType = 'audio/webm'
  ondataavailable: ((e: { data: Blob }) => void) | null = null
  onstop: (() => void) | null = null
  constructor() {
    recorders.push(this)
  }
  start() {
    this.state = 'recording'
  }
  stop() {
    this.state = 'inactive'
    this.ondataavailable?.({ data: new Blob([this.segment]) })
    this.onstop?.()
  }
}
class FakeSpeech {
  continuous = false
  interimResults = false
  onresult: ((e: any) => void) | null = null
  onerror = null
  onend: (() => void) | null = null
  aborted = false
  constructor() {
    engine = this
  }
  start() {}
  stop() {}
  abort() {
    this.aborted = true
    this.onend?.()
  }
  emit(text: string) {
    this.onresult?.({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: text } }] })
  }
}
const button = (label: string) => container.querySelector(`button[aria-label="${label}"]`) as HTMLButtonElement
const flush = async () => {
  await Promise.resolve()
  await Promise.resolve()
  await Promise.resolve()
}
beforeEach(async () => {
  win = new Window({ url: 'https://localhost' })
  tracksStopped = 0
  recorders = []
  Object.assign(globalThis, {
    window: win,
    document: win.document,
    navigator: win.navigator,
    HTMLElement: win.HTMLElement,
    Event: win.Event,
    MediaRecorder: FakeRecorder,
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  Object.defineProperty(win, 'SpeechRecognition', { value: FakeSpeech, configurable: true })
  Object.defineProperty(win.navigator, 'mediaDevices', {
    value: { getUserMedia: async () => ({ getTracks: () => [{ stop: () => tracksStopped++ }] }) },
    configurable: true,
  })
  api.me = async () => ({ id: 'user', username: 'user', email: '', first_name: '', last_name: '' })
  api.voicePreferences = async () => prefs
  api.saveVoicePreferences = async value => value
  api.classifyVoicePhrase = async (_id, phrase) => ({
    category: phrase === 'aside' ? 'interruption' : 'valid',
    cleaned_text: phrase,
    confidence: 1,
    matched_hotword: null,
    action: null,
    reason: '',
  })
  api.transcribeVoice = async () => {
    throw new Error('offline')
  }
  container = win.document.createElement('div')
  win.document.body.append(container)
  const { createRoot } = await import('react-dom/client')
  root = createRoot(container)
})
afterEach(() => {
  act(() => root.unmount())
  api.me = original.me
  api.voicePreferences = original.preferences
  api.saveVoicePreferences = original.save
  api.classifyVoicePhrase = original.classify
  api.transcribeVoice = original.transcribe
})

test('classifies and overrides excluded speech, sends filtered fallback while recording continues, then cleans up', async () => {
  const sent: string[] = []
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('hello')
    engine.emit('aside')
    await flush()
  })
  const aside = [...container.querySelectorAll('button')].find(el => el.textContent === 'aside')!
  expect(aside.className).toContain('text-amber-300')
  await act(async () => {
    aside.click()
    await flush()
  })
  await act(async () => {
    button('Send voice message').click()
    await flush()
  })
  expect(sent).toEqual(['hello aside'])
  expect(recorders.length).toBe(2)
  expect(recorders[1].state).toBe('recording')
  expect(engine.aborted).toBe(false)
  expect(container.textContent).toContain('✓ Sent')
  act(() => root.unmount())
  expect(engine.aborted).toBe(true)
  expect(tracksStopped).toBe(1)
})

test('executes a configured send hotword after preceding classifications', async () => {
  const sent: string[] = []
  api.classifyVoicePhrase = async (_id, phrase) =>
    phrase === 'send it'
      ? {
          category: 'hotword_command',
          cleaned_text: '',
          confidence: 1,
          matched_hotword: 'send it',
          action: 'send',
          reason: '',
        }
      : { category: 'valid', cleaned_text: phrase, confidence: 1, matched_hotword: null, action: null, reason: '' }
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('hello')
    engine.emit('send it')
    await flush()
    await flush()
  })
  expect(sent).toEqual(['hello'])
  expect(recorders[1].state).toBe('recording')
  expect(engine.aborted).toBe(false)
})

test('restores a failed send instead of marking it sent', async () => {
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async () => {
          throw new Error('offline')
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('hello')
    await flush()
  })
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
  })
  expect(container.textContent).toContain('Send failed')
  expect(container.textContent).not.toContain('✓ Sent')
  expect([...container.querySelectorAll('button')].some(el => el.textContent === 'hello')).toBe(true)
})

test('loads and saves per-user settings and removes a hotword', async () => {
  const saved: (typeof prefs)[] = []
  api.saveVoicePreferences = async value => {
    saved.push(value as typeof prefs)
    return value
  }
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async () => {}}
      />,
    )
    await flush()
  })
  await act(async () => {
    button('Voice settings').click()
    await flush()
  })
  const toggle = container.querySelector<HTMLInputElement>('input[type=checkbox]')!
  await act(async () => {
    toggle.click()
    await flush()
  })
  expect(saved[0].corrective_pass_enabled).toBe(false)
  await act(async () => {
    button('Delete send it').click()
    await flush()
  })
  expect(saved[1].hotwords).toEqual([])
})

test('adds and edits custom hotwords', async () => {
  const saved: any[] = []
  api.saveVoicePreferences = async value => {
    saved.push(value)
    return value
  }
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async () => {}}
      />,
    )
    await flush()
  })
  await act(async () => {
    button('Voice settings').click()
    await flush()
  })
  const input = container.querySelector<HTMLInputElement>('input[aria-label="Hotword phrase"]')!
  const setValue = Object.getOwnPropertyDescriptor(win.HTMLInputElement.prototype, 'value')!.set!
  await act(async () => {
    setValue.call(input, 'clear please')
    input.dispatchEvent(new win.Event('input', { bubbles: true }))
    await flush()
  })
  await act(async () => {
    ;[...container.querySelectorAll('button')].find(el => el.textContent === 'Add')!.click()
    await flush()
  })
  expect(saved[0].hotwords.map((item: any) => item.phrase)).toEqual(['send it', 'clear please'])
  await act(async () => {
    button('Edit clear please').click()
    await flush()
  })
  await act(async () => {
    setValue.call(input, 'go now')
    input.dispatchEvent(new win.Event('input', { bubbles: true }))
    await flush()
  })
  await act(async () => {
    ;[...container.querySelectorAll('button')].find(el => el.textContent === 'Save')!.click()
    await flush()
  })
  expect(saved[1].hotwords.map((item: any) => item.phrase)).toEqual(['send it', 'go now'])
})

test('does not send a recording after the signed-in account changes', async () => {
  const sent: string[] = []
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('hello')
    await flush()
  })
  api.me = async () => ({ id: 'other', username: 'other', email: '', first_name: '', last_name: '' })
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
  })
  expect(sent).toEqual([])
  expect(container.textContent).toContain('Send failed')
})

test('renders pending phrases and awaits classification when sending', async () => {
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.classifyVoicePhrase>>>()
  const sent: string[] = []
  api.classifyVoicePhrase = () => pending.promise
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('hello')
    await flush()
  })
  expect(container.textContent).toContain('Classifying…')
  await act(async () => {
    button('Send voice message').click()
    button('Send voice message').click()
    await flush()
  })
  expect(sent).toEqual([])
  await act(async () => {
    pending.resolve({
      category: 'valid',
      cleaned_text: 'hello',
      confidence: 1,
      matched_hotword: null,
      action: null,
      reason: '',
    })
    await flush()
    await flush()
  })
  expect(sent).toEqual(['hello'])
  expect(recorders.length).toBe(2)
})

test('offline defaults split trailing hotwords before classification and commands cannot be included', async () => {
  const sent: string[] = [],
    classified: string[] = []
  api.voicePreferences = () => new Promise(() => {})
  api.classifyVoicePhrase = async (_id, text) => {
    classified.push(text)
    throw new Error('offline')
  }
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('deploy the fix SEND IT!')
    await flush()
    await flush()
  })
  expect(classified).toEqual(['deploy the fix'])
  expect(sent).toEqual(['deploy the fix'])
  const command = [...container.querySelectorAll('button')].find(el => el.textContent?.includes('ϟ'))!
  expect(command.disabled).toBe(true)
})

test('clears private audio and skips corrective upload for excluded speech', async () => {
  let uploads = 0
  const sent: string[] = []
  api.voicePreferences = async () => {
    throw new Error('offline')
  }
  api.transcribeVoice = async () => {
    uploads++
    return { text: 'wrong' }
  }
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('private')
    await flush()
  })
  await act(async () => {
    engine.emit('clear buffer')
    await flush()
  })
  expect(recorders.length).toBe(2)
  await act(async () => {
    engine.emit('hello')
    engine.emit('aside')
    engine.emit('send it')
    await flush()
    await flush()
  })
  expect(sent).toEqual(['hello'])
  expect(uploads).toBe(0)
})

test('serializes consecutive sends while recording and preserves newer lines on failure', async () => {
  const first = Promise.withResolvers<void>()
  const sent: string[] = []
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
          if (text === 'first') await first.promise
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('first')
    await flush()
  })
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
  })
  await act(async () => {
    engine.emit('second')
    await flush()
  })
  await act(async () => {
    button('Send voice message').click()
    await flush()
  })
  await act(async () => {
    engine.emit('third')
    await flush()
  })
  expect(sent).toEqual(['first'])
  expect(recorders.length).toBe(3)
  await act(async () => {
    first.reject(new Error('offline'))
    await flush()
    await flush()
  })
  expect(sent).toEqual(['first', 'second'])
  expect(
    [...container.querySelectorAll('button')].filter(el => ['first', 'third'].includes(el.textContent || '')).length,
  ).toBe(2)
})

test('sends interim speech and renders a visible markdown reply with a working indicator', async () => {
  const sent: string[] = []
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply="**Hello**"
        working
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  expect(container.querySelector('strong')?.textContent).toBe('Hello')
  expect(container.textContent).toContain('Bot is working…')
  const toggle = container.querySelector('button[aria-expanded]') as HTMLButtonElement
  await act(async () => {
    toggle.click()
  })
  expect(container.querySelector('strong')).toBeNull()
  await act(async () => {
    toggle.click()
  })
  expect(container.querySelector('strong')?.textContent).toBe('Hello')
  await act(async () => {
    engine.onresult?.({ resultIndex: 0, results: [{ isFinal: false, 0: { transcript: 'hello interim' } }] })
    button('Send voice message').click()
    await flush()
    await flush()
  })
  expect(sent).toEqual(['hello interim'])
})

test('transcribes recorder audio without speech recognition and removes a trailing hotword', async () => {
  const sent: string[] = []
  Object.defineProperty(win, 'SpeechRecognition', { value: undefined, configurable: true })
  api.transcribeVoice = async () => ({ text: 'hello fallback Send it!' })
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  expect(container.textContent).toContain('Audio capture mode')
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
  })
  expect(sent).toEqual(['hello fallback'])
  expect(recorders.length).toBe(2)
})

test('restarts with a fresh recognition instance and sets its language', async () => {
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async () => {}}
      />,
    )
    await flush()
  })
  const first = engine
  expect((first as any).lang).toBe(win.navigator.language || 'en-US')
  await act(async () => {
    first.onend?.()
    await new Promise(resolve => setTimeout(resolve, 300))
  })
  expect(engine).not.toBe(first)
})

test('send hotword with punctuation waits for the preceding classification', async () => {
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.classifyVoicePhrase>>>()
  const sent: string[] = []
  api.classifyVoicePhrase = () => pending.promise
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    engine.emit('hello')
    engine.emit('Send it!')
    await flush()
  })
  expect(container.textContent).toContain('Classifying…')
  expect(sent).toEqual([])
  await act(async () => {
    pending.resolve({
      category: 'valid',
      cleaned_text: 'hello',
      confidence: 1,
      matched_hotword: null,
      action: null,
      reason: '',
    })
    await flush()
    await flush()
    await flush()
  })
  expect(sent).toEqual(['hello'])
})

test('selects a supported recorder MIME type', async () => {
  let selected: MediaRecorderOptions | undefined
  class TypedRecorder extends FakeRecorder {
    static isTypeSupported(type: string) {
      return type === 'audio/mp4'
    }
    constructor(_stream: MediaStream, options?: MediaRecorderOptions) {
      super()
      selected = options
    }
  }
  Object.assign(globalThis, { MediaRecorder: TypedRecorder })
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async () => {}}
      />,
    )
    await flush()
  })
  expect(selected?.mimeType).toBe('audio/mp4')
})

const renderVoice = async (sent: string[]) => {
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async text => {
          sent.push(text)
        }}
      />,
    )
    await flush()
  })
}

test('manual interim send ignores results from the detached engine', async () => {
  const sent: string[] = []
  await renderVoice(sent)
  const old = engine
  await act(async () => {
    old.onresult?.({ resultIndex: 0, results: [{ isFinal: false, 0: { transcript: 'hello world' } }] })
    button('Send voice message').click()
    old.emit('hello world')
    await flush()
    await flush()
  })
  expect(old.aborted).toBe(true)
  expect(sent).toEqual(['hello world'])
  expect([...container.querySelectorAll('button')].some(el => el.textContent === 'hello world')).toBe(false)
})

test('send hotword snapshots the boundary before later speech', async () => {
  const sent: string[] = []
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof api.classifyVoicePhrase>>>()
  api.classifyVoicePhrase = () => pending.promise
  await renderVoice(sent)
  await act(async () => {
    engine.emit('hello send it')
    engine.emit('next message')
    engine.onresult?.({ resultIndex: 0, results: [{ isFinal: false, 0: { transcript: 'and more' } }] })
    await flush()
  })
  await act(async () => {
    pending.resolve({
      category: 'valid',
      cleaned_text: 'hello',
      confidence: 1,
      matched_hotword: null,
      action: null,
      reason: '',
    })
    await flush()
    await flush()
    await flush()
  })
  expect(sent).toEqual(['hello'])
  expect(container.textContent).toContain('and more')
})

test('normal no-speech pauses continue restarting recognition', async () => {
  await renderVoice([])
  for (let i = 0; i < 7; i++) {
    const old = engine
    await act(async () => {
      ;(old.onerror as any)?.({ error: 'no-speech' })
      old.onend?.()
      await new Promise(resolve => setTimeout(resolve, 270))
    })
    expect(engine).not.toBe(old)
  }
  expect(container.textContent).not.toContain('Audio capture mode')
})

test('stop preserves capture audio and failed transcription can be retried', async () => {
  const sent: string[] = []
  Object.defineProperty(win, 'SpeechRecognition', { value: undefined, configurable: true })
  let calls = 0
  api.transcribeVoice = async (_id, blob, signal) => {
    expect(blob.size).toBeGreaterThan(0)
    expect(signal.aborted).toBe(false)
    if (++calls === 1) throw new Error('offline')
    return { text: 'recovered' }
  }
  await renderVoice(sent)
  await act(async () => {
    button('Stop listening').click()
    button('Send voice message').click()
    await flush()
    await flush()
  })
  expect(container.textContent).toContain('Send failed')
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
    await flush()
  })
  expect(sent).toEqual(['recovered'])
})

test('capture stop and resume transcribes each segment and strips the combined hotword', async () => {
  const sent: string[] = []
  const segments: string[] = []
  Object.defineProperty(win, 'SpeechRecognition', { value: undefined, configurable: true })
  api.transcribeVoice = async (_id, blob) => {
    segments.push(await blob.text())
    return { text: segments.length === 1 ? 'hello send' : 'it' }
  }
  await renderVoice(sent)
  await act(async () => {
    button('Stop listening').click()
  })
  await act(async () => {
    button('Resume listening').click()
    await flush()
  })
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
    await flush()
  })
  expect(segments).toEqual(['audio-1', 'audio-2'])
  expect(sent).toEqual(['hello'])
})

test('failed capture transcription restores every segment before newly recorded audio', async () => {
  const sent: string[] = []
  const segments: string[] = []
  Object.defineProperty(win, 'SpeechRecognition', { value: undefined, configurable: true })
  api.transcribeVoice = async (_id, blob) => {
    const segment = await blob.text()
    segments.push(segment)
    if (segments.length === 2) throw new Error('offline')
    return {
      text: ({ 'audio-1': 'hello', 'audio-2': 'there', 'audio-3': 'friend' } as Record<string, string>)[segment],
    }
  }
  await renderVoice(sent)
  await act(async () => {
    button('Stop listening').click()
  })
  await act(async () => {
    button('Resume listening').click()
    await flush()
  })
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
    await flush()
  })
  expect(container.textContent).toContain('Send failed')
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
    await flush()
    await flush()
  })
  expect(segments).toEqual(['audio-1', 'audio-2', 'audio-1', 'audio-2', 'audio-3'])
  expect(sent).toEqual(['hello there friend'])
})

test('audio-only transcription survives a slow provider and restores text after send failure', async () => {
  Object.defineProperty(win, 'SpeechRecognition', { value: undefined, configurable: true })
  const pending = Promise.withResolvers<{ text: string }>()
  let signal: AbortSignal | undefined
  api.transcribeVoice = async (_id, _blob, supplied) => {
    signal = supplied
    return pending.promise
  }
  await act(async () => {
    root.render(
      <ExpandedVoice
        sessionId="s"
        title="Thread"
        bot="Bot"
        tags={[]}
        reply=""
        working={false}
        onClose={() => {}}
        onSend={async () => {
          throw new Error('offline')
        }}
      />,
    )
    await flush()
  })
  await act(async () => {
    button('Send voice message').click()
    await flush()
    await flush()
  })
  await act(async () => {
    await new Promise(resolve => setTimeout(resolve, 8100))
  })
  expect(signal?.aborted).toBe(false)
  await act(async () => {
    pending.resolve({ text: 'recovered draft' })
    await flush()
    await flush()
  })
  expect([...container.querySelectorAll('button')].some(el => el.textContent === 'recovered draft')).toBe(true)
}, 12000)
