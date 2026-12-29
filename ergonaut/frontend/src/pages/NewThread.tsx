import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import { api } from '../api'
import { useDraft } from '../draft'
import ModelPicker, { useBotModels } from '../components/ModelPicker'
import {
  ComposerDictationOverlay,
  ComposerVoice,
  useComposerAttachments,
  useComposerVoice,
} from '../components/VoiceRecorder'

// Start a thread by writing its first message (with files). The thread gets a title from the
// message right away, and a generated one (new_thread_metadata) a moment later.
export function NewThread({ onChange, userId }: { onChange: () => void; userId: string }) {
  const { name = '' } = useParams()
  return <NewThreadComposer key={`${name}.${userId}`} name={name} onChange={onChange} userId={userId} />
}

function NewThreadComposer({ name, onChange, userId }: { name: string; onChange: () => void; userId: string }) {
  const navigate = useNavigate()
  const location = useLocation()
  // Devbox drafts can contain private chat links; do not reuse them across accounts.
  const draftKey = name === 'devbox' ? `new-thread.${name}.user.${userId}` : `new-thread.${name}`
  const [text, saveText] = useDraft(draftKey)
  const [files, setFiles] = useComposerAttachments<File>(draftKey)
  const [busy, setBusy] = useState(false)
  const [model, setModel] = useState('')
  const [error, setError] = useState('')
  const [uncertainThread, setUncertainThread] = useState('')
  const models = useBotModels(name)
  const [voiceSession, setVoiceSession] = useState<{ bot: string; id: string } | null>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const picker = useRef<HTMLInputElement>(null)
  const appliedLocation = useRef<string | null>(null)
  const mounted = useRef(false)
  const activeDraft = useRef(draftKey)
  activeDraft.current = draftKey
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [draftKey])
  const { setText, displayText, onComposerChange, submit, voiceActive, voice, dictation } = useComposerVoice({
    draftKey,
    text,
    setText: saveText,
    composer,
    onSend: start,
    canSubmit: !busy,
  })

  // Drafts do not have a session yet; use the bot's main chat for voice usage accounting.
  useEffect(() => {
    if (!name) return
    let current = true
    api
      .openRoot(name)
      .then(session => {
        if (current) setVoiceSession({ bot: name, id: session.id })
      })
      .catch(() => {
        if (current) setVoiceSession(null)
      })
    return () => {
      current = false
    }
  }, [name])

  useEffect(() => {
    const state = location.state
    if (name !== 'devbox' || !state || typeof state !== 'object' || !('debugSourceUrl' in state)) return
    if (appliedLocation.current === location.key) return
    appliedLocation.current = location.key
    const { debugSourceUrl, ...remainingState } = state as Record<string, unknown>
    if (typeof debugSourceUrl === 'string') {
      try {
        const url = new URL(debugSourceUrl)
        if (
          url.origin === window.location.origin &&
          /^\/s\/[0-9a-f-]+$/i.test(url.pathname) &&
          !url.search &&
          !url.hash
        ) {
          setText(current => (current ? `${current}\n\n${url.href}` : url.href))
        }
      } catch {
        // Ignore malformed navigation state.
      }
    }
    navigate(
      { pathname: location.pathname, search: location.search, hash: location.hash },
      {
        replace: true,
        state: Object.keys(remainingState).length ? remainingState : null,
      },
    )
  }, [location, name, navigate, setText])

  function add(list: FileList | File[] | null) {
    if (list?.length) setFiles(current => [...current, ...Array.from(list)])
    if (picker.current) picker.current.value = ''
  }

  async function start(message: string) {
    if ((!message.trim() && !files.length) || busy) return
    setBusy(true)
    setError('')
    setUncertainThread('')
    let createdThread = ''
    let sendingThread = false
    try {
      const title = message.trim() || `(${files.map(f => f.name).join(', ')})`
      const thread = await api.newThread(name, '', title, model)
      createdThread = thread.id
      const ids = []
      for (const file of files) ids.push((await api.uploadAttachment(thread.id, file)).id)
      sendingThread = true
      await api.send(thread.id, message, ids)
      sendingThread = false
      setText(current => (current === message ? '' : current))
      setFiles(current => current.filter(file => !files.includes(file)))
      onChange()
      if (mounted.current && activeDraft.current === draftKey) navigate(`/s/${thread.id}`)
      // The generated title lands a moment later; refresh the sidebar for it.
      setTimeout(onChange, 4000)
    } catch (e) {
      const message = String((e as Error).message ?? e)
      const explanation = sendingThread
        ? `${message} Send may have succeeded; check the new conversation before retrying.`
        : message
      setError(explanation)
      setUncertainThread(createdThread)
      setBusy(false)
      throw Object.assign(new Error(explanation), { threadId: createdThread })
    }
  }

  return (
    <div className="page-content h-full overflow-y-auto">
      <p className="eyebrow">New thread</p>
      <h1 className="page-title mt-3">New thread / {name}</h1>
      <p className="page-lede mt-3">Set the model, write your first prompt, and add context files before starting.</p>
      <div className="mt-8 flex flex-wrap items-center gap-3">
        <ModelPicker models={models} value={model} onPick={setModel} large />
      </div>
      {!!files.length && (
        <div className="mb-2 flex flex-wrap gap-2">
          {files.map((file, i) => (
            <span
              key={`${file.name}-${i}`}
              className="flex items-center gap-1 rounded-full border border-zinc-300 px-2 py-0.5 text-xs dark:border-zinc-700"
            >
              📎 {file.name}
              <button
                className="text-zinc-400 hover:text-red-600"
                title="Remove"
                onClick={() => setFiles(current => current.filter((_, j) => j !== i))}
              >
                ✕
              </button>
            </span>
          ))}
        </div>
      )}
      <p className="eyebrow mt-8">Your first message</p>
      <form
        className="surface-card mt-3 max-w-3xl p-4"
        onDragOver={e => e.preventDefault()}
        onDrop={e => {
          e.preventDefault()
          add(e.dataTransfer.files)
        }}
        onSubmit={e => {
          e.preventDefault()
          void submit()
        }}
      >
        <input ref={picker} type="file" multiple hidden onChange={e => add(e.target.files)} />
        <div className="relative">
          <textarea
            autoFocus
            ref={composer}
            value={displayText}
            disabled={busy}
            onChange={e => onComposerChange(e.target.value)}
            onPaste={e => {
              const pasted = Array.from(e.clipboardData.files)
              if (pasted.length) {
                e.preventDefault()
                add(pasted)
              }
            }}
            onKeyDown={e => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                void submit()
              }
            }}
            rows={4}
            aria-label="First message"
            placeholder={dictation.preview.trim() ? '' : "What's this thread about?"}
            className={`block w-full resize-none rounded-card border border-stroke bg-raised px-4 py-3 focus:outline-none${
              dictation.preview.trim() ? ' composer-dictation-masked' : ''
            }`}
          />
          <ComposerDictationOverlay
            dictation={dictation}
            textarea={composer}
            className="border border-transparent px-4 py-3"
            maxHeight={240}
          />
        </div>
        <div className="mt-3 flex items-center gap-3 border-t border-stroke pt-3">
          <button
            type="button"
            disabled={busy}
            title="Attach images, PDFs or other files"
            className="rounded-control px-2 py-2 text-sm font-semibold text-mint hover:bg-raised disabled:opacity-50"
            onClick={() => picker.current?.click()}
          >
            + Attach
          </button>
          {voiceSession?.bot === name && (
            <ComposerVoice
              key={draftKey}
              sessionId={voiceSession.id}
              contextScope="bot_only"
              disabled={busy}
              {...voice}
            />
          )}
          <button
            disabled={busy || (!text.trim() && !files.length && !voiceActive)}
            className="ml-auto rounded-control bg-accent px-5 py-2.5 font-semibold text-canvas disabled:opacity-50"
          >
            {busy ? 'Starting…' : 'Send'}
          </button>
        </div>
      </form>
      <button
        type="button"
        className="mt-6 flex min-h-20 w-full max-w-sm flex-col items-center justify-center rounded-card border border-accent bg-indigo-tint/50 px-4 py-3 text-sm font-semibold text-ink hover:bg-indigo-tint"
        onClick={() => picker.current?.click()}
      >
        Drop files here to attach
        <span className="mt-1 text-xs font-normal text-muted">or browse from your device</span>
      </button>
      {busy && (
        <p
          role="status"
          className="mt-6 inline-flex items-center gap-3 rounded-card border border-mint bg-surface px-4 py-3 text-sm font-semibold"
        >
          <span className="h-3 w-3 rounded-full bg-indigo-500" aria-hidden="true" />
          Working · generating reply
        </p>
      )}
      {error && (
        <div
          role="alert"
          className="mt-6 flex max-w-xl flex-wrap items-center gap-3 rounded-card border border-danger bg-surface px-4 py-3 text-sm"
        >
          <span className="h-3 w-3 shrink-0 rounded-full bg-danger" aria-hidden="true" />
          <span className="font-semibold">Request failed</span>
          <button type="button" className="font-semibold text-accent hover:underline" onClick={() => void submit()}>
            Retry
          </button>
          <span className="min-w-0 flex-1 text-muted">{error}</span>
          {uncertainThread && (
            <Link className="text-accent underline" to={`/s/${uncertainThread}`}>
              Check conversation
            </Link>
          )}
        </div>
      )}
    </div>
  )
}
