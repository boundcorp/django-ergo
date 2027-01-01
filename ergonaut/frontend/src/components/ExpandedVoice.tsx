import { useEffect, useRef, useState } from 'react'
import { api, type VoiceHotword, type VoicePhrase, type VoicePreferences } from '../api'

export const DEFAULT_VOICE_HOTWORDS: VoiceHotword[] = [
  { phrase: 'send it', action: 'send' },
  { phrase: 'send message', action: 'send' },
  { phrase: 'scratch that', action: 'clear' },
  { phrase: 'clear buffer', action: 'clear' },
  { phrase: 'undo last', action: 'undo' },
  { phrase: 'stop listening', action: 'stop' },
  { phrase: 'new line', action: 'newline' },
]
const defaultPreferences = { corrective_pass_enabled: true, hotwords: DEFAULT_VOICE_HOTWORDS }
const normalize = (text: string) =>
  text
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s]/gu, '')
    .trim()
    .replace(/\s+/g, ' ')
export function splitHotword(text: string, hotwords: VoiceHotword[]) {
  const tokens = [...text.matchAll(/\S+/g)]
  for (const command of [...hotwords].sort((a, b) => b.phrase.length - a.phrase.length)) {
    for (let i = 0; i < tokens.length; i++) {
      if (normalize(text.slice(tokens[i].index)) === normalize(command.phrase))
        return { text: text.slice(0, tokens[i].index).trim(), command }
    }
  }
  return { text, command: undefined }
}

type SpeechResult = { isFinal: boolean; 0: { transcript: string } }
type SpeechEvent = { resultIndex: number; results: ArrayLike<SpeechResult> }
type Recognition = {
  continuous: boolean
  interimResults: boolean
  onresult: ((e: SpeechEvent) => void) | null
  onerror: ((e: { error: string }) => void) | null
  onend: (() => void) | null
  start(): void
  stop(): void
  abort(): void
}
type RecognitionConstructor = new () => Recognition
type Line = { id: number; text: string; category: VoicePhrase['category']; included: boolean }
type Turn = { id: number; text: string; status: 'sending' | 'sent' | 'failed' }

export function ExpandedVoice({
  sessionId,
  title,
  bot,
  tags,
  reply,
  working,
  disabled = false,
  onClose,
  onSend,
}: {
  sessionId: string
  title: string
  bot: string
  tags: string[]
  reply: string
  working: boolean
  disabled?: boolean
  onClose: () => void
  onSend: (text: string) => Promise<void>
}) {
  const [lines, setLines] = useState<Line[]>([])
  const linesRef = useRef<Line[]>([])
  const [turns, setTurns] = useState<Turn[]>([])
  const [interim, setInterim] = useState('')
  const [error, setError] = useState('')
  const [listening, setListening] = useState(false)
  const [settings, setSettings] = useState(false)
  const [preferences, setPreferences] = useState<VoicePreferences>(defaultPreferences)
  const prefRef = useRef<VoicePreferences>(defaultPreferences)
  const [phrase, setPhrase] = useState('')
  const [action, setAction] = useState<VoiceHotword['action']>('send')
  const [custom, setCustom] = useState('')
  const [editing, setEditing] = useState<number | null>(null)
  const [level, setLevel] = useState(0)
  const stream = useRef<MediaStream | null>(null)
  const recognition = useRef<Recognition | null>(null)
  const recorder = useRef<MediaRecorder | null>(null)
  const chunks = useRef(new Map<MediaRecorder, { parts: Blob[]; bytes: number; overflow: boolean }>())
  const audioContext = useRef<AudioContext | null>(null)
  const frame = useRef(0)
  const alive = useRef(true)
  const sequence = useRef(0)
  const queue = useRef<Promise<void>>(Promise.resolve())
  const classifications = useRef(new Set<AbortController>())
  const sendQueue = useRef<Promise<void>>(Promise.resolve())
  const tainted = useRef(false)
  const sliceVersion = useRef(0)
  const pendingPhrases = useRef(0)
  const generation = useRef(0)
  const restartTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const resumeRef = useRef<() => void>(() => {})
  const disabledRef = useRef(disabled)
  disabledRef.current = disabled
  const account = useRef<Promise<string> | null>(null)
  const sendRef = useRef<() => void>(() => {})
  const setBuffer = (value: Line[]) => {
    linesRef.current = value
    setLines(value)
  }
  const stop = () => {
    if (restartTimer.current) clearTimeout(restartTimer.current)
    const engine = recognition.current
    recognition.current = null
    engine?.abort()
    if (recorder.current) {
      const old = recorder.current
      chunks.current.delete(old)
      if (old.state !== 'inactive') old.stop()
    }
    recorder.current = null
    stream.current?.getTracks().forEach(track => track.stop())
    stream.current = null
    cancelAnimationFrame(frame.current)
    void audioContext.current?.close()
    audioContext.current = null
    setListening(false)
  }
  const startRecorder = (media: MediaStream) => {
    const next = new MediaRecorder(media)
    chunks.current.set(next, { parts: [], bytes: 0, overflow: false })
    next.ondataavailable = event => {
      const entry = chunks.current.get(next)
      if (!entry || !event.data.size || entry.overflow) return
      entry.bytes += event.data.size
      if (entry.bytes > 10 * 1024 * 1024) {
        entry.parts = []
        entry.overflow = true
      } else entry.parts.push(event.data)
    }
    try {
      next.start(1000)
    } catch (error) {
      chunks.current.delete(next)
      throw error
    }
    recorder.current = next
    return next
  }
  const rotate = (): Promise<Blob | null> => {
    const old = recorder.current
    sliceVersion.current++
    if (!old || !stream.current || old.state === 'inactive') return Promise.resolve(null)
    try {
      startRecorder(stream.current)
    } catch {
      chunks.current.delete(old)
      recorder.current = null
      old.stop()
      return Promise.resolve(null)
    }
    return new Promise(resolve => {
      old.onstop = () => {
        const entry = chunks.current.get(old)
        chunks.current.delete(old)
        resolve(!entry || entry.overflow ? null : new Blob(entry.parts, { type: old.mimeType }))
      }
      old.stop()
    })
  }
  const discard = () => {
    tainted.current = false
    void rotate()
  }
  const submit = (trailingHotword?: string) => {
    if (disabledRef.current || !alive.current) return
    const selected = linesRef.current.filter(line => line.included && line.category !== 'hotword_command')
    const draft = selected
      .map(line => line.text)
      .join(' ')
      .replace(/ *\n */g, '\n')
      .trim()
    if (!draft) return
    const dirty = tainted.current || pendingPhrases.current > (trailingHotword ? 1 : 0)
    const corrective = prefRef.current.corrective_pass_enabled
    const audio = rotate()
    tainted.current = false
    const selectedIds = new Set(selected.map(line => line.id))
    setBuffer(linesRef.current.filter(line => !selectedIds.has(line.id)))
    const id = ++sequence.current
    setTurns(value => [...value, { id, text: draft, status: 'sending' }])
    sendQueue.current = sendQueue.current.then(async () => {
      let text = draft
      try {
        const initialAccount = await account.current
        const currentAccount = (await api.me()).id
        if (initialAccount && currentAccount !== initialAccount) throw new Error('Account changed')
        if (!initialAccount) account.current = Promise.resolve(currentAccount)
        const blob = await audio
        if (!dirty && corrective && blob?.size) {
          const controller = new AbortController()
          const timeout = window.setTimeout(() => controller.abort(), 8000)
          try {
            text =
              (
                await api.transcribeVoice(sessionId, blob, controller.signal, {
                  validDraft: draft,
                  trailingHotword,
                })
              ).text.trim() || draft
          } catch {
            /* use filtered draft */
          } finally {
            clearTimeout(timeout)
          }
        }
        if (!alive.current) return
        await onSend(text)
        if (alive.current)
          setTurns(value => value.map(turn => (turn.id === id ? { ...turn, text, status: 'sent' } : turn)))
      } catch {
        if (alive.current) {
          setTurns(value => value.map(turn => (turn.id === id ? { ...turn, status: 'failed' } : turn)))
          tainted.current = true // restored text has no corresponding clean recording
          setBuffer([...selected, ...linesRef.current])
          setError('Send could not be confirmed. Check the conversation before retrying; your draft was restored.')
        }
      }
    })
  }
  sendRef.current = () => submit()
  const execute = (command: VoiceHotword) => {
    setBuffer([
      ...linesRef.current,
      { id: ++sequence.current, text: command.phrase, category: 'hotword_command', included: false },
    ])
    if (command.action === 'send') {
      submit(command.phrase)
      return
    }
    if (command.action === 'clear') {
      generation.current++
      setBuffer([])
      discard()
      return
    }
    if (command.action === 'undo') {
      const index = linesRef.current.map(line => line.included).lastIndexOf(true)
      tainted.current = true
      if (index >= 0) setBuffer(linesRef.current.filter((_, n) => n !== index))
      if (!linesRef.current.some(line => line.included)) discard()
      return
    }
    if (command.action === 'stop') {
      stop()
      return
    }
    const text = command.action === 'newline' ? '\n' : command.text
    if (text) {
      // Synthetic text cannot safely be reconstructed from audio.
      tainted.current = true
      const line: Line = { id: ++sequence.current, text, category: 'valid', included: true }
      setBuffer(command.action === 'prefix' ? [line, ...linesRef.current] : [...linesRef.current, line])
    }
  }
  useEffect(() => {
    alive.current = true
    account.current = api
      .me()
      .then(user => user.id)
      .catch(() => '')
    let cancelled = false
    api
      .voicePreferences()
      .then(value => {
        if (!cancelled) {
          prefRef.current = value
          setPreferences(value)
        }
      })
      .catch(() => {
        if (!cancelled) setError('Could not load voice settings.')
      })
    const Speech =
      (
        window as unknown as {
          SpeechRecognition?: RecognitionConstructor
          webkitSpeechRecognition?: RecognitionConstructor
        }
      ).SpeechRecognition ||
      (window as unknown as { webkitSpeechRecognition?: RecognitionConstructor }).webkitSpeechRecognition
    if (!Speech || !navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
      setError('This browser does not support live transcription.')
      return () => {
        cancelled = true
        alive.current = false
        stop()
      }
    }
    const startListening = () => {
      if (linesRef.current.some(line => line.included)) tainted.current = true
      void navigator.mediaDevices
        .getUserMedia({ audio: true })
        .then(media => {
          if (cancelled) {
            media.getTracks().forEach(track => track.stop())
            return
          }
          stream.current = media
          try {
            startRecorder(media)
          } catch {
            setError('Audio recording is unavailable.')
            stop()
            return
          }
          try {
            const context = new AudioContext()
            audioContext.current = context
            const analyser = context.createAnalyser()
            analyser.fftSize = 256
            context.createMediaStreamSource(media).connect(analyser)
            const data = new Uint8Array(analyser.frequencyBinCount)
            const animate = () => {
              analyser.getByteTimeDomainData(data)
              const rms = Math.sqrt(data.reduce((sum, n) => sum + ((n - 128) / 128) ** 2, 0) / data.length)
              setLevel(Math.min(1, rms * 6))
              frame.current = requestAnimationFrame(animate)
            }
            animate()
          } catch {
            /* waveform is optional */
          }
          const engine = new Speech()
          recognition.current = engine
          engine.continuous = true
          engine.interimResults = true
          let retries = 0
          let recognitionError = false
          engine.onresult = event => {
            retries = 0
            recognitionError = false
            let pending = ''
            for (let i = event.resultIndex; i < event.results.length; i++) {
              const result = event.results[i],
                spoken = result[0].transcript.trim()
              if (!result.isFinal) {
                pending += spoken
                continue
              }
              if (!spoken) continue
              const { text, command } = splitHotword(spoken, prefRef.current.hotwords)
              if (!text && command && command.action !== 'send') {
                execute(command)
                continue
              }
              const version = generation.current
              const audioVersion = sliceVersion.current
              pendingPhrases.current++
              queue.current = queue.current.then(async () => {
                try {
                  if (version !== generation.current) return
                  if (text) {
                    const controller = new AbortController()
                    classifications.current.add(controller)
                    const timer = window.setTimeout(() => controller.abort(), 4000)
                    let result: VoicePhrase
                    try {
                      result = await api.classifyVoicePhrase(
                        sessionId,
                        text,
                        linesRef.current.slice(-4).map(line => line.text),
                        prefRef.current.hotwords,
                        controller.signal,
                      )
                    } catch {
                      result = {
                        category: 'valid',
                        cleaned_text: text,
                        confidence: 0,
                        matched_hotword: null,
                        action: null,
                        reason: 'Offline',
                      }
                    } finally {
                      clearTimeout(timer)
                      classifications.current.delete(controller)
                    }
                    if (cancelled || !alive.current || version !== generation.current) return
                    if (result.category !== 'valid' || audioVersion !== sliceVersion.current) tainted.current = true
                    setBuffer([
                      ...linesRef.current,
                      {
                        id: ++sequence.current,
                        text: result.cleaned_text || text,
                        category: result.category,
                        included: result.category === 'valid',
                      },
                    ])
                  }
                  if (command) execute(command)
                } finally {
                  pendingPhrases.current--
                }
              })
            }
            setInterim(pending)
          }
          engine.onerror = event => {
            if (event.error !== 'aborted') {
              recognitionError = true
              setError(`Speech recognition: ${event.error}`)
              if (['not-allowed', 'service-not-allowed', 'audio-capture'].includes(event.error)) stop()
            }
          }
          engine.onend = () => {
            if (recognition.current !== engine) return
            if (recognitionError && ++retries > 5) {
              stop()
              return
            }
            if (restartTimer.current) clearTimeout(restartTimer.current)
            restartTimer.current = setTimeout(
              () => {
                if (recognition.current !== engine) return
                try {
                  engine.start()
                } catch {
                  recognitionError = true
                  engine.onend?.()
                }
              },
              recognitionError ? Math.min(1000 * 2 ** (retries - 1), 16000) : 250,
            )
          }
          try {
            engine.start()
            setListening(true)
          } catch {
            setError('Could not start speech recognition.')
            stop()
          }
        })
        .catch(() => {
          if (!cancelled) setError('Microphone permission was denied or unavailable.')
        })
    }
    resumeRef.current = startListening
    startListening()
    return () => {
      cancelled = true
      alive.current = false
      classifications.current.forEach(controller => controller.abort())
      classifications.current.clear()
      stop()
    }
  }, [sessionId])
  const save = async (value: VoicePreferences) => {
    try {
      const saved = await api.saveVoicePreferences(value)
      prefRef.current = saved
      setPreferences(saved)
      setError('')
    } catch {
      setError('Could not save voice settings.')
    }
  }
  return (
    <div
      className="fixed inset-0 z-50 flex flex-col bg-slate-950 text-slate-100"
      role="dialog"
      aria-label="Expanded voice transcription"
    >
      <header className="flex items-center gap-3 border-b border-slate-800 p-4">
        <button onClick={onClose} aria-label="Close voice mode">
          ←
        </button>
        <div className="min-w-0 flex-1">
          <div className="text-xs text-slate-400">{bot}</div>
          <div className="truncate font-semibold">{title}</div>
          {tags.length > 0 && <span className="text-xs text-sky-300">Tag Lens: {tags.join(', ')}</span>}
        </div>
        <button onClick={() => setSettings(!settings)} aria-label="Voice settings">
          ⋯
        </button>
      </header>
      {settings && preferences && (
        <section className="max-h-80 overflow-y-auto border-b border-slate-800 p-4">
          <label>
            <input
              type="checkbox"
              checked={preferences.corrective_pass_enabled}
              onChange={e => void save({ ...preferences, corrective_pass_enabled: e.target.checked })}
            />{' '}
            Corrective pass
          </label>
          <ul>
            {preferences.hotwords.map((item, index) => (
              <li key={item.phrase} className="flex justify-between gap-2 py-1">
                <span>
                  {item.phrase} → {item.action} {item.text}
                </span>
                <span>
                  <button
                    aria-label={`Edit ${item.phrase}`}
                    onClick={() => {
                      setEditing(index)
                      setPhrase(item.phrase)
                      setAction(item.action)
                      setCustom(item.text || '')
                    }}
                  >
                    Edit
                  </button>{' '}
                  <button
                    aria-label={`Delete ${item.phrase}`}
                    onClick={() => {
                      setEditing(null)
                      void save({ ...preferences, hotwords: preferences.hotwords.filter((_, i) => i !== index) })
                    }}
                  >
                    ×
                  </button>
                </span>
              </li>
            ))}
          </ul>
          <div className="flex flex-wrap gap-2">
            <input
              aria-label="Hotword phrase"
              className="bg-slate-800 p-2"
              value={phrase}
              onChange={e => setPhrase(e.target.value)}
            />
            <select
              aria-label="Hotword action"
              className="bg-slate-800"
              value={action}
              onChange={e => setAction(e.target.value as VoiceHotword['action'])}
            >
              {['send', 'clear', 'undo', 'stop', 'newline', 'text', 'prefix'].map(value => (
                <option key={value}>{value}</option>
              ))}
            </select>
            {(action === 'text' || action === 'prefix') && (
              <input
                aria-label="Custom text"
                className="bg-slate-800 p-2"
                value={custom}
                onChange={e => setCustom(e.target.value)}
              />
            )}
            <button
              onClick={() => {
                const item = { phrase, action, ...(action === 'text' || action === 'prefix' ? { text: custom } : {}) }
                void save({
                  ...preferences,
                  hotwords:
                    editing === null
                      ? [...preferences.hotwords, item]
                      : preferences.hotwords.map((old, i) => (i === editing ? item : old)),
                })
                setPhrase('')
                setCustom('')
                setEditing(null)
              }}
            >
              {editing === null ? 'Add' : 'Save'}
            </button>
          </div>
        </section>
      )}
      <details className="border-b border-slate-800 p-4">
        <summary>{working ? 'Bot is working…' : 'Latest reply'}</summary>
        <p className="mt-2 text-sm text-slate-300">{reply || 'No reply yet.'}</p>
      </details>
      <main className="flex-1 overflow-y-auto p-5 space-y-3">
        {turns.map(turn => (
          <div key={turn.id}>
            <p>{turn.text}</p>
            <p className="text-xs text-slate-400">
              {turn.status === 'sending' ? 'Cleaning & sending…' : turn.status === 'sent' ? '✓ Sent' : 'Send failed'}
            </p>
          </div>
        ))}
        {lines.map(line => (
          <button
            key={line.id}
            disabled={line.category === 'hotword_command'}
            onClick={() => {
              tainted.current = true
              setBuffer(
                linesRef.current.map(item => (item.id === line.id ? { ...item, included: !item.included } : item)),
              )
              if (!linesRef.current.some(item => item.included)) discard()
            }}
            className={`block text-left ${line.category === 'valid' ? 'text-emerald-300' : line.category === 'hotword_command' ? 'text-purple-400' : line.category === 'interruption' ? 'text-amber-300' : 'text-slate-500 line-through'} ${line.included ? '' : 'opacity-60'}`}
            title="Tap to include or exclude"
          >
            {line.category === 'hotword_command' && 'ϟ '}
            {line.text}
          </button>
        ))}
        <p className="italic text-slate-500">{interim}</p>
        {error && (
          <p role="alert" className="text-amber-300">
            {error}
          </p>
        )}
      </main>
      <footer className="p-5 text-center">
        <div className="mb-4 flex h-10 items-center justify-center gap-1" aria-label="Microphone level">
          {Array.from({ length: 11 }, (_, i) => (
            <span
              key={i}
              className="w-1 rounded-full bg-blue-400"
              style={{ height: `${4 + level * (20 + 12 * (1 - Math.abs(i - 5) / 5))}px` }}
            />
          ))}
        </div>
        <p className="text-xs text-slate-400">Auto-send off · Say “send it” or tap Send</p>
        <div className="mt-4 flex justify-center gap-5">
          <button
            className="h-14 w-14 rounded-full border border-slate-500"
            onClick={() => (listening ? stop() : resumeRef.current())}
            aria-label={listening ? 'Stop listening' : 'Resume listening'}
          >
            ■
          </button>
          <button
            className="h-14 w-14 rounded-full bg-blue-500 text-xl"
            onClick={() => sendRef.current()}
            aria-label="Send voice message"
            disabled={disabled}
          >
            ➤
          </button>
        </div>
      </footer>
    </div>
  )
}
