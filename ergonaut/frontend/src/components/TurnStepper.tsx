import { useEffect, useMemo, useRef, useState } from 'react'
import type { RefObject } from 'react'
import type { Call, Message } from '../api'
import { isHumanTurnMessage, objectValue, textValue } from '../calmTranscript'

export type Turn = {
  index: number
  total: number
  line: number
  userSnippet: string
  botSnippet: string | null
  timestamp: string | null
  tags: string[]
}
function snippet(value: string): string {
  const plain = value
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/<[^>]*>/g, ' ')
    .replace(/[`*_~#>|]/g, '')
    .replace(/\s+/g, ' ')
    .trim()
  return plain.length > 120 ? `${plain.slice(0, 117).trimEnd()}…` : plain
}
export function extractTurns(messages: Message[], activeTagScope?: string[], calls: Call[] = []): Turn[] {
  const results = new Map(
    messages.flatMap(m => m.blocks.flatMap(b => (b.type === 'tool_result' ? [[b.tool_use_id, b] as const] : []))),
  )
  const turns: Turn[] = []
  const replyTexts = new Set<string>()
  const addTags = (turn: Turn, tags?: string[]) => {
    for (const tag of tags ?? []) {
      if (tag && !turn.tags.includes(tag)) turn.tags.push(tag)
    }
  }
  for (const message of messages) {
    if (isHumanTurnMessage(message)) {
      const text = message.blocks
        .filter(b => b.type === 'text')
        .map(b => b.text)
        .join(' ')
      const attachment = message.blocks.find(b => b.type === 'attachment')
      const date = message.timestamp ? new Date(message.timestamp) : null
      turns.push({
        index: turns.length + 1,
        total: 0,
        line: message.line,
        userSnippet:
          snippet(text) || (attachment?.type === 'attachment' ? attachment.label || 'Attachment' : 'Message'),
        botSnippet: null,
        timestamp: date && !Number.isNaN(date.getTime()) ? date.toLocaleString() : null,
        tags: [...(message.tags ?? [])],
      })
      continue
    }
    if (message.role !== 'assistant' || message.author?.kind === 'system' || message.provenance?.kind === 'event')
      continue
    let turn = turns[turns.length - 1]
    const call = calls.find(
      c =>
        c.kind === 'chat_reply' &&
        c.first_sequence != null &&
        c.first_sequence <= message.line &&
        (c.last_sequence == null || c.last_sequence >= message.line),
    )
    // A lens can match only the assistant side of a turn. Keep a navigable
    // anchor even when the human row was excluded by the tag filter.
    if (activeTagScope?.length && (!turn || (call?.first_sequence != null && turn.line < call.first_sequence))) {
      turns.push({
        index: turns.length + 1,
        total: 0,
        line: message.line,
        userSnippet: 'Assistant reply',
        botSnippet: null,
        timestamp: message.timestamp,
        tags: [],
      })
      turn = turns[turns.length - 1]
    }
    if (!turn) continue
    for (const block of message.blocks) {
      if (block.type === 'tool_use' && block.name === 'send_reply') {
        const result = results.get(block.id)
        const input = objectValue(block.input)
        if (result?.is_error || (input.update_reply_id && !result)) continue
        const raw = textValue(input.text)
        const text = snippet(raw)
        if (text) {
          turn.botSnippet = text
          replyTexts.add(raw)
          addTags(turn, message.tags)
        }
      } else if (block.type === 'text') {
        const echo = [...replyTexts].some(
          reply => block.text === reply || block.text.startsWith(`${reply}\n\nSuggested replies:`),
        )
        const text = snippet(block.text)
        if (echo) {
          addTags(turn, message.tags)
        } else if (text) {
          turn.botSnippet = text
          addTags(turn, message.tags)
        }
      }
    }
  }
  const wanted = activeTagScope?.filter(Boolean) ?? []
  const filtered = wanted.length ? turns.filter(turn => turn.tags.some(t => wanted.includes(t))) : turns
  return filtered.map((turn, idx) => ({ ...turn, index: idx + 1, total: filtered.length }))
}
export function TurnStepper({
  messages,
  transcriptRef,
  activeTagScope,
  calls = [],
}: {
  messages: Message[]
  calls?: Call[]
  transcriptRef: RefObject<HTMLDivElement | null>
  activeTagScope?: string[]
}) {
  const turns = useMemo(() => extractTurns(messages, activeTagScope, calls), [messages, activeTagScope, calls])
  const [active, setActive] = useState<number | null>(null)
  const [shown, setShown] = useState<number | null>(null)
  const [popoverTop, setPopoverTop] = useState(0)
  const railRef = useRef<HTMLDivElement>(null)
  const navigating = useRef(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => {
    const scroller = transcriptRef.current
    if (!scroller || turns.length < 2) return
    let frame = 0
    const update = () => {
      frame = 0
      if (navigating.current) return
      const threshold = scroller.getBoundingClientRect().top + 32
      let line = turns[0].line
      for (const turn of turns) {
        const el = scroller.querySelector<HTMLElement>(`#m-${turn.line}`)
        if (el && el.getBoundingClientRect().top <= threshold) line = turn.line
      }
      if (
        scroller.scrollHeight > scroller.clientHeight &&
        scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2
      )
        line = turns[turns.length - 1].line
      setActive(line)
    }
    const onScroll = () => {
      if (!frame) frame = requestAnimationFrame(update)
    }
    update()
    const interrupt = () => {
      navigating.current = false
      if (timer.current) clearTimeout(timer.current)
    }
    const finish = () => {
      interrupt()
      update()
    }
    scroller.addEventListener('scroll', onScroll, { passive: true })
    scroller.addEventListener('scrollend', finish)
    scroller.addEventListener('wheel', interrupt, { passive: true })
    scroller.addEventListener('touchstart', interrupt, { passive: true })
    return () => {
      scroller.removeEventListener('scroll', onScroll)
      scroller.removeEventListener('scrollend', finish)
      scroller.removeEventListener('wheel', interrupt)
      scroller.removeEventListener('touchstart', interrupt)
      if (frame) cancelAnimationFrame(frame)
    }
  }, [turns, transcriptRef])
  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current)
    },
    [],
  )
  if (turns.length < 2) return null
  const show = (line: number, button: HTMLElement) => {
    const rail = railRef.current
    if (rail)
      setPopoverTop(
        Math.max(
          0,
          Math.min(button.getBoundingClientRect().top - rail.getBoundingClientRect().top, rail.clientHeight - 1),
        ),
      )
    setShown(line)
  }
  const selected = turns.find(t => t.line === shown)
  return (
    <div
      ref={railRef}
      className="absolute inset-y-3 right-1 z-10 hidden w-9 items-center md:flex"
      data-testid="turn-stepper"
      onKeyDown={e => {
        if (e.key === 'Escape') setShown(null)
      }}
    >
      <nav
        aria-label="Conversation turns"
        className="flex max-h-full w-full flex-col items-center overflow-y-auto py-2"
      >
        {turns.map(turn => (
          <button
            key={turn.line}
            type="button"
            aria-label={`Turn ${turn.index} of ${turn.total}`}
            aria-current={(active ?? turns[0].line) === turn.line ? 'step' : undefined}
            className="group flex h-6 w-8 shrink-0 items-center justify-center rounded-full focus-visible:outline-2 focus-visible:outline-accent"
            onMouseEnter={e => show(turn.line, e.currentTarget)}
            onMouseLeave={() => setShown(null)}
            onFocus={e => show(turn.line, e.currentTarget)}
            onBlur={() => setShown(null)}
            onClick={() => {
              const scroller = transcriptRef.current
              const target = scroller?.querySelector<HTMLElement>(`#m-${turn.line}`)
              if (!scroller || !target) return
              setActive(turn.line)
              navigating.current = true
              if (timer.current) clearTimeout(timer.current)
              timer.current = setTimeout(() => {
                navigating.current = false
              }, 700)
              scroller.scrollTo({
                top:
                  scroller.scrollTop + target.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 24,
                behavior: 'smooth',
              })
            }}
          >
            <span
              aria-hidden="true"
              className={
                (active ?? turns[0].line) === turn.line
                  ? 'h-2.5 w-2.5 rounded-full bg-accent'
                  : 'h-2 w-2 rounded-full bg-muted group-hover:bg-accent'
              }
            />
          </button>
        ))}
      </nav>
      {selected && (
        <div
          role="tooltip"
          className="pointer-events-none absolute right-full w-64 max-w-[50vw] -translate-y-1/2 rounded-card border border-stroke bg-surface p-3 text-xs text-ink shadow-lg"
          style={{ top: `clamp(5rem, ${popoverTop + 12}px, calc(100% - 5rem))` }}
        >
          <div className="flex justify-between gap-2 text-muted">
            <span>
              {selected.index} of {selected.total}
            </span>
            {selected.timestamp && <time>{selected.timestamp}</time>}
          </div>
          <p className="mt-2">
            <span className="font-semibold">You: </span>
            {selected.userSnippet}
          </p>
          <p className="mt-2">
            <span className="font-semibold">Bot: </span>
            {selected.botSnippet ?? 'No reply yet'}
          </p>
        </div>
      )}
    </div>
  )
}
