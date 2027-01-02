import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { api } from '../src/api'
import { ExpandedVoice } from '../src/components/ExpandedVoice'

let speech: FakeSpeech
let speeches: FakeSpeech[]
let recorders: FakeRecorder[]
let stopTrack: ReturnType<typeof vi.fn>
class FakeSpeech {
  continuous = false; interimResults = false; onresult: ((event: any) => void) | null = null; onerror = null; onend: (() => void) | null = null
  abort = vi.fn(); start = vi.fn(); stop = vi.fn()
  constructor() { speech = this; speeches.push(this) }
  emit(text: string) { this.onresult?.({ resultIndex: 0, results: [{ isFinal: true, 0: { transcript: text } }] }) }
}
class FakeRecorder {
  state = 'inactive'; mimeType = 'audio/webm'; ondataavailable: ((event: { data: Blob }) => void) | null = null; onstop: (() => void) | null = null
  constructor() { recorders.push(this) }
  start() { this.state = 'recording' }
  stop() { this.state = 'inactive'; this.ondataavailable?.({ data: new Blob(['audio']) }); this.onstop?.() }
}
beforeEach(() => {
  speeches = []; recorders = []; stopTrack = vi.fn()
  vi.stubGlobal('SpeechRecognition', FakeSpeech); vi.stubGlobal('MediaRecorder', FakeRecorder)
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop: stopTrack }] }) } })
  vi.spyOn(api, 'me').mockResolvedValue({ id: 'user', username: 'user', email: '', first_name: '', last_name: '' })
  vi.spyOn(api, 'voicePreferences').mockResolvedValue({ corrective_pass_enabled: true, hotwords: [] })
  vi.spyOn(api, 'classifyVoicePhrase').mockImplementation(async (_id, phrase) => ({ category: phrase === 'aside' ? 'irrelevant' : 'valid', cleaned_text: phrase, confidence: 1, matched_hotword: null, action: null, reason: '' }))
  vi.spyOn(api, 'transcribeVoice').mockRejectedValue(new Error('offline'))
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals() })
const view = (send: (text: string) => Promise<void>) => render(<ExpandedVoice sessionId="s" title="Thread" bot="Bot" tags={[]} reply="" working={false} onClose={() => {}} onSend={send} />)

test('marks excluded speech, permits an override, and keeps recording when sent', async () => {
  const send = vi.fn(async (_text: string) => {})
  const { unmount } = view(send)
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('hello'); speech.emit('aside') })
  const aside = await screen.findByText('aside')
  expect(aside.className).toContain('line-through')
  fireEvent.click(aside)
  fireEvent.click(screen.getByRole('button', { name: 'Send voice message' }))
  await waitFor(() => expect(send).toHaveBeenCalledWith('hello aside'))
  expect(recorders[1].state).toBe('recording')
  expect(speech.abort).not.toHaveBeenCalled()
  unmount()
  expect(speech.abort).toHaveBeenCalledOnce()
  expect(stopTrack).toHaveBeenCalledOnce()
})

test('does not mark a rejected send as sent', async () => {
  view(async () => { throw new Error('offline') })
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('hello') })
  await screen.findByText('hello')
  fireEvent.click(screen.getByRole('button', { name: 'Send voice message' }))
  await screen.findByText('Send failed')
  expect(screen.queryByText('✓ Sent')).toBeNull()
})

test('default hotwords work before preferences load and offline without classifying commands', async () => {
  vi.mocked(api.voicePreferences).mockReturnValue(new Promise(() => {}))
  vi.mocked(api.classifyVoicePhrase).mockRejectedValue(new Error('offline'))
  const send = vi.fn(async (_text: string) => {})
  view(send)
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('deploy the fix SEND IT!') })
  await waitFor(() => expect(send).toHaveBeenCalledWith('deploy the fix'))
  expect(api.classifyVoicePhrase).toHaveBeenCalledWith('s', 'deploy the fix', expect.anything(), expect.anything(), expect.anything())
  expect(api.classifyVoicePhrase).toHaveBeenCalledTimes(1)
  expect(api.transcribeVoice).toHaveBeenCalledWith('s', expect.anything(), expect.anything(), { validDraft: 'deploy the fix', trailingHotword: 'send it' })
  const command = screen.getByRole('button', { name: /ϟ send it/ }) as HTMLButtonElement
  expect(command.disabled).toBe(true)
})

test('cleared and excluded recordings are never uploaded', async () => {
  vi.mocked(api.voicePreferences).mockRejectedValue(new Error('offline'))
  const send = vi.fn(async (_text: string) => {})
  view(send)
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('private chatter') })
  await screen.findByText('private chatter')
  await act(async () => { speech.emit('scratch that') })
  expect(screen.queryByText('private chatter')).toBeNull()
  expect(recorders.length).toBe(2)
  await act(async () => { speech.emit('hello'); speech.emit('aside'); speech.emit('send it') })
  await waitFor(() => expect(send).toHaveBeenCalledWith('hello'))
  expect(api.transcribeVoice).not.toHaveBeenCalled()
  expect(screen.getByText('aside')).toBeDefined()
})

test('undo and manual exclusion rotate when no included lines remain', async () => {
  vi.mocked(api.voicePreferences).mockRejectedValue(new Error('offline'))
  view(async () => {})
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('first') })
  fireEvent.click(await screen.findByText('first'))
  expect(recorders.length).toBe(2)
  await act(async () => { speech.emit('second') })
  await screen.findByText('second')
  await act(async () => { speech.emit('undo last') })
  expect(recorders.length).toBe(3)
})

test('queues two turns during a blocked send and restores only failed lines', async () => {
  let reject!: (error: Error) => void
  const first = new Promise<void>((_resolve, fail) => { reject = fail })
  const send = vi.fn().mockImplementationOnce(() => first).mockResolvedValue(undefined)
  view(send)
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('first'); speech.emit('aside') })
  await screen.findByText('aside')
  fireEvent.click(screen.getByRole('button', { name: 'Send voice message' }))
  await waitFor(() => expect(send).toHaveBeenCalledTimes(1))
  await act(async () => { speech.emit('second') })
  await screen.findByText('second')
  fireEvent.click(screen.getByRole('button', { name: 'Send voice message' }))
  await waitFor(() => expect(recorders.length).toBe(3))
  await act(async () => { speech.emit('third') })
  await screen.findByText('third')
  expect(send).toHaveBeenCalledTimes(1)
  await act(async () => { reject(new Error('offline')) })
  await waitFor(() => expect(send).toHaveBeenCalledTimes(2))
  expect(send.mock.calls.map(call => call[0])).toEqual(['first', 'second'])
  expect(screen.getByRole('button', { name: 'first' })).toBeDefined()
  expect(screen.getByRole('button', { name: 'third' })).toBeDefined()
  expect(screen.getByRole('button', { name: 'aside' })).toBeDefined()
  expect(screen.getByText('Send failed')).toBeDefined()
})

test('recovers account identity after initial me failure using one check per send', async () => {
  vi.mocked(api.me).mockRejectedValueOnce(new Error('offline'))
  const send = vi.fn(async (_text: string) => {})
  view(send)
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('hello') })
  await screen.findByText('hello')
  fireEvent.click(screen.getByRole('button', { name: 'Send voice message' }))
  await waitFor(() => expect(send).toHaveBeenCalledWith('hello'))
  expect(api.me).toHaveBeenCalledTimes(2)
})

test('stop can resume and send is disabled when the parent forbids sending', async () => {
  const send = vi.fn(async (_text: string) => {})
  const props = { sessionId: 's', title: 'Thread', bot: 'Bot', tags: [], reply: '', working: false, onClose: () => {}, onSend: send }
  render(<ExpandedVoice {...props} disabled />)
  await waitFor(() => expect(speech).toBeDefined())
  expect((screen.getByRole('button', { name: 'Send voice message' }) as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(screen.getByRole('button', { name: 'Stop listening' }))
  fireEvent.click(screen.getByRole('button', { name: 'Resume listening' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Stop listening' })).toBeDefined())
})

test('recognition network errors back off exponentially and stop at the retry cap', async () => {
  view(async () => {})
  await waitFor(() => expect(speech).toBeDefined())
  vi.useFakeTimers()
  try {
    for (let retry = 0; retry < 5; retry++) {
      const engine = speech
      act(() => { (engine.onerror as any)?.({ error: 'network' }); engine.onend?.() })
      const starts = speeches.length
      act(() => { vi.advanceTimersByTime(1000 * 2 ** retry - 1) })
      expect(speeches.length).toBe(starts)
      act(() => { vi.advanceTimersByTime(1) })
      expect(speeches.length).toBe(starts + 1)
    }
    act(() => { (speech.onerror as any)?.({ error: 'network' }); speech.onend?.(); vi.advanceTimersByTime(32000) })
    expect(speeches.length).toBe(6)
    expect(screen.getByText(/Audio capture mode/)).toBeDefined()
  } finally { vi.useRealTimers() }
})

test('custom hotwords execute offline without entering classification', async () => {
  vi.mocked(api.voicePreferences).mockResolvedValue({ corrective_pass_enabled: false, hotwords: [{ phrase: 'ship now', action: 'send' }] })
  vi.mocked(api.classifyVoicePhrase).mockRejectedValue(new Error('offline'))
  const send = vi.fn(async (_text: string) => {})
  view(send)
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('hello') })
  await screen.findByText('hello')
  await act(async () => { speech.emit('SHIP NOW!') })
  await waitFor(() => expect(send).toHaveBeenCalledWith('hello'))
  expect(api.classifyVoicePhrase).toHaveBeenCalledTimes(1)
  expect(api.transcribeVoice).not.toHaveBeenCalled()
})

test('spoken stop resumes without closing the overlay', async () => {
  vi.mocked(api.voicePreferences).mockRejectedValue(new Error('offline'))
  view(async () => {})
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('stop listening') })
  expect(speech.abort).toHaveBeenCalledOnce()
  fireEvent.click(screen.getByRole('button', { name: 'Resume listening' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Stop listening' })).toBeDefined())
})

test('clean corrective transcription times out at eight seconds and sends the valid draft', async () => {
  vi.mocked(api.transcribeVoice).mockImplementation((_id, _audio, signal) => new Promise((_resolve, reject) => {
    signal.addEventListener('abort', () => reject(new Error('timeout')))
  }))
  const send = vi.fn(async (_text: string) => {})
  view(send)
  await waitFor(() => expect(speech).toBeDefined())
  await act(async () => { speech.emit('hello') })
  await screen.findByText('hello')
  fireEvent.click(screen.getByRole('button', { name: 'Send voice message' }))
  await waitFor(() => expect(api.transcribeVoice).toHaveBeenCalledOnce())
  // The actual timeout is observed via the signal; no provider is contacted.
  const signal = vi.mocked(api.transcribeVoice).mock.calls[0][2]
  expect(signal.aborted).toBe(false)
  await waitFor(() => expect(send).toHaveBeenCalledWith('hello'), { timeout: 8500 })
  expect(signal.aborted).toBe(true)
}, 10000)
