import type { AttachmentFile, Block, Call, Compaction, Message, RealtimeVoiceSession, SentCard } from './api'
import { resultText } from './toolFormat'

export type ToolResult = Extract<Block, { type: 'tool_result' }>
export type ToolUse = Extract<Block, { type: 'tool_use' }>

export const REPLY_TOOL = 'send_reply'
// Chats with reply updates on (django_ergo.conversation.reply_updates): a reply posted or revised mid-turn.
export const INTERIM_TOOL = 'ergo_interim_reply'

export const SEND_TOOLS: Record<string, true> = {
  ergo_thread_send: true,
  ergo_message_up: true,
  ergo_thread_forward: true,
}

export const THREAD_TOOLS: Record<string, true> = {
  ...SEND_TOOLS,
  ergo_thread_list: true,
  ergo_thread_resolve: true,
  ergo_thread_archive: true,
  ergo_thread_stop: true,
  ergo_bot_list: true,
}

export const WORKER_TOOLS = new Set(['ergo_agent_start', 'orca_start_worker', 'ergo_worker_start'])

const SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const RESUME_NOTE = /^\[Resume\] Your last turn stopped before it finished \((.*?)\)\./
const THREAD_HEADER =
  /^\[(Message|Reply|Report) from (.+?) \(thread [0-9a-f-]+\)(?:\. [^\]]*| to your message: “([^”]*)”)\]\n\n([\s\S]*)$/

export type Interim = {
  type?: string
  text?: string
  suggestions?: string[]
  attachments?: unknown
  action?: string
  reply_id?: string
  revision?: number
}

export function objectValue(value: unknown): Record<string, unknown> {
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value)
    } catch {
      return {}
    }
  }
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {}
}

export function textValue(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

export function shortId(value: string): string {
  return SESSION_ID.test(value) ? value.slice(0, 8) : value
}

export function fromThread(text: string) {
  const match = THREAD_HEADER.exec(text)
  if (!match) return null
  const kind = match[1].toLowerCase() as 'message' | 'reply' | 'report'
  return { kind, who: match[2], about: match[3] ?? '', body: match[4] }
}

/** Ergo also stores each ChatReply as plain assistant text (for engines that replay history); the reply bubble already shows it. */
export function echoesReply(text: string, replies: string[]): boolean {
  return replies.some(r => text === r || text.startsWith(`${r}\n\nSuggested replies:`))
}

/** A call that revises another reply (accepted or not). */
export function isRevisionUse(block: ToolUse): boolean {
  const input = (block.input ?? {}) as Interim & { update_reply_id?: string }
  return (
    (block.name === INTERIM_TOOL && input.action !== 'append') || (block.name === REPLY_TOOL && !!input.update_reply_id)
  )
}

export function isWakeEventMessage(message: Message): boolean {
  const isEvent = message.author?.kind === 'system' || message.provenance?.kind === 'event'
  if (!isEvent) return false
  const ref = message.author?.ref ?? ''
  return ref === 'wake' || ref === 'recurring_wake'
}

export function resumeReason(message: Message): string | null {
  if (message.role !== 'user' || message.blocks.length !== 1 || message.blocks[0].type !== 'text') return null
  const match = RESUME_NOTE.exec(message.blocks[0].text)
  return match ? match[1] : null
}

/** Whether a message is a primary human turn (for turn stepper indexing). */
export function isHumanTurnMessage(message: Message): boolean {
  if (message.role !== 'user') return false
  if (message.author?.kind === 'system' || message.author?.kind === 'bot' || message.provenance?.kind === 'event')
    return false
  if (message.provenance?.kind && message.provenance.origin && message.provenance.kind !== 'forwarded') return false
  if (resumeReason(message) !== null) return false
  const hasVisibleContent = message.blocks.some(block => {
    if (block.type === 'attachment') return true
    if (block.type === 'text') return !(!message.author?.kind && fromThread(block.text))
    return false
  })
  return hasVisibleContent
}

/** Format elapsed milliseconds into a calm disclosure duration like `<1s`, `43s`, `2m 15s`, `1h 5m`. */
export function formatWorkDuration(ms: number): string {
  const clamped = Math.max(0, ms)
  if (clamped < 1000) return '<1s'
  const totalSeconds = Math.round(clamped / 1000)
  if (totalSeconds < 60) return `${totalSeconds}s`
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  if (minutes < 60) return seconds > 0 ? `${minutes}m ${seconds}s` : `${minutes}m`
  const hours = Math.floor(minutes / 60)
  const remMinutes = minutes % 60
  return remMinutes > 0 ? `${hours}h ${remMinutes}m` : `${hours}h`
}

/** Extract the human-readable target name for a SEND_TOOLS call (e.g. `devbox` or thread title). */
export function sendToolTarget(
  use: ToolUse,
  result: ToolResult | undefined,
  known: Map<string, string>,
  cards: Map<string, SentCard>,
): string {
  const args = objectValue(use.input)
  const raw = result ? resultText(result.content) : ''
  let parsed: unknown = raw
  try {
    parsed = JSON.parse(raw)
  } catch {
    // Plain text result.
  }
  const data = objectValue(parsed)
  const card = cards.get(textValue(data.message_id))
  const inputId = textValue(args.thread_id) || textValue(args.thread)
  const id = textValue(data.session_id) || textValue(data.thread_id) || (SESSION_ID.test(inputId) ? inputId : '')
  const bot = textValue(card?.thread.bot) || textValue(data.bot) || textValue(args.bot)
  if (bot) return bot
  const title =
    textValue(card?.thread.title) ||
    textValue(data.title) ||
    textValue(data.forwarded_to) ||
    textValue(data.sent_to) ||
    (textValue(data.thread) !== 'new' ? textValue(data.thread) : '') ||
    known.get(id)
  if (title) return title
  if (use.name === 'ergo_message_up') return 'parent'
  if (SESSION_ID.test(inputId)) return shortId(inputId)
  if (inputId && inputId !== 'new') return inputId
  return 'thread'
}

export type WorkEntry =
  | { kind: 'call_header'; message: Message; call: Call }
  | { kind: 'event'; message: Message }
  | { kind: 'resume'; message: Message; reason: string }
  | { kind: 'block'; message: Message; blockIndex: number; block: Block }
  | { kind: 'context_panel'; message: Message; call: Call }

export type WorkRun = {
  id: string
  anchorLine: number
  entries: WorkEntry[]
  lines: Set<number>
  toolUses: ToolUse[]
  stepCount: number
  targets: string[]
  startedAt: number | null
  endedAt: number | null
  isLive: boolean
  turnIndex: number | null
}

export type CalmSlot =
  | { kind: 'voice'; voices: RealtimeVoiceSession[] }
  | { kind: 'work'; run: WorkRun }
  | {
      kind: 'message'
      key: string
      message: Message
      turnIndex: number | null
      renderMode: 'event' | 'attributed' | 'parts'
      partIndices: number[]
      showAnchor: boolean
      showSentFrom: boolean
      showContext: boolean
      compactions?: Compaction[]
    }
  | { kind: 'bot_files'; key: string; line: number; files: AttachmentFile[] }
  | { kind: 'compaction'; key: string; compaction: Compaction }

function formatTargets(targets: string[]): string {
  if (targets.length === 1) return targets[0]
  if (targets.length === 2) return `${targets[0]}, ${targets[1]}`
  return `${targets[0]}, ${targets[1]} +${targets.length - 2}`
}

/** Build the quiet disclosure text for a work run. */
export function workRunLabel(
  run: WorkRun,
  now?: number,
): { text: string; durationText: string | null; isLive: boolean } {
  let elapsedMs: number | null = null
  if (run.isLive) {
    if (run.startedAt != null) {
      const refNow = now ?? Date.now()
      const recordedSpan = run.endedAt != null ? Math.max(0, run.endedAt - run.startedAt) : 0
      // Historical fixtures with mock timestamps (>1h old) shouldn't show "Working · 300d" when no explicit `now` is passed.
      if (now === undefined && run.endedAt != null && recordedSpan > 0 && refNow - run.endedAt > 3_600_000) {
        elapsedMs = recordedSpan
      } else {
        elapsedMs = Math.max(recordedSpan, refNow - run.startedAt)
      }
    }
  } else if (run.startedAt != null && run.endedAt != null) {
    elapsedMs = Math.max(0, run.endedAt - run.startedAt)
  }

  const durationText = elapsedMs != null ? formatWorkDuration(elapsedMs) : null
  const stepsLabel = `${run.stepCount} ${run.stepCount === 1 ? 'step' : 'steps'}`

  if (run.isLive) {
    if (run.targets.length > 0) {
      const targetText = formatTargets(run.targets)
      return {
        text:
          durationText && durationText !== '<1s'
            ? `Coordinating with ${targetText} · ${durationText}`
            : `Coordinating with ${targetText}…`,
        durationText,
        isLive: true,
      }
    }
    return {
      text: durationText && durationText !== '<1s' ? `Working · ${durationText}` : 'Working…',
      durationText,
      isLive: true,
    }
  }

  if (run.targets.length > 0) {
    const targetText = formatTargets(run.targets)
    const suffix = durationText ?? (run.stepCount > 0 ? stepsLabel : '')
    return {
      text: suffix ? `Coordinating with ${targetText} · ${suffix}` : `Coordinating with ${targetText}`,
      durationText,
      isLive: false,
    }
  }

  return {
    text: durationText ? `Worked for ${durationText}` : `Worked · ${stepsLabel}`,
    durationText,
    isLive: false,
  }
}

type DraftRun = {
  id: string
  anchorLine: number
  entries: WorkEntry[]
  lines: Set<number>
  toolUses: ToolUse[]
  otherSteps: number
  timestamps: number[]
  targets: string[]
  turnIndex: number | null
  hasTrailingReplyTs: number | null
}

/**
 * Partition messages into calm transcript slots:
 * - Primary human messages and bot replies (plus pending approvals, attachments/artifacts, and non-wake events) stay inline.
 * - All internal work between them (tool calls including failed ones, SEND_TOOLS, worker starts, thinking, context,
 *   call headers, and wake events) folds into a single WorkRun disclosure per contiguous work stretch.
 */
export function buildCalmLayout(params: {
  messages: Message[]
  calls: Call[]
  results: Map<string, ToolResult>
  pending: Set<string>
  replies: string[]
  starts: Map<number, Call>
  loadedReplies: Set<string>
  made: Map<number, AttachmentFile[]>
  contexts: Map<number, Call>
  compactions: Compaction[]
  voiceBefore: Map<number, RealtimeVoiceSession[]>
  known: Map<string, string>
  cards: Map<string, SentCard>
}): Map<number, CalmSlot[]> {
  const {
    messages,
    calls,
    results,
    pending,
    replies,
    starts,
    loadedReplies,
    made,
    contexts,
    compactions,
    voiceBefore,
    known,
    cards,
  } = params

  // Index tool_result timestamps by tool_use_id so work duration captures tool execution time.
  const resultTimestamps = new Map<string, { line: number; ts: number | null }>()
  for (const m of messages) {
    const ts = m.timestamp ? Date.parse(m.timestamp) : NaN
    const validTs = Number.isNaN(ts) ? null : ts
    for (const block of m.blocks) {
      if (block.type === 'tool_result') resultTimestamps.set(block.tool_use_id, { line: m.line, ts: validTs })
    }
  }

  const byLine = new Map<number, CalmSlot[]>()
  const pushSlot = (line: number, slot: CalmSlot) => {
    const list = byLine.get(line)
    if (list) list.push(slot)
    else byLine.set(line, [slot])
  }

  let currentTurnIndex = -1
  let openRun: DraftRun | null = null
  const getOpenRun = (): DraftRun | null => openRun
  const pendingDeferredAfterRun: { line: number; slot: CalmSlot }[] = []
  const placedMadeLines = new Set<number>()
  const placedCompactionIds = new Set<string>()
  const placedVoiceLines = new Set<number>()

  const findOwningCall = (minLine: number, maxLine: number): Call | undefined =>
    calls.find(c => c.first_sequence != null && c.first_sequence <= maxLine && (c.last_sequence ?? Infinity) >= minLine)

  const finalizeRun = (trailingReplyTs: number | null = null, hasFollowingPrimary = false) => {
    if (!openRun) return
    const run = openRun
    openRun = null

    if (run.toolUses.length === 0 && run.otherSteps === 0 && run.entries.length === 0) return
    // If the run only collected metadata like call_header with zero actual work steps, drop it in calm mode.
    const stepCount = run.toolUses.length || run.otherSteps
    if (stepCount === 0) return

    let minLine = Infinity
    let maxLine = -Infinity
    for (const line of run.lines) {
      if (line < minLine) minLine = line
      if (line > maxLine) maxLine = line
    }
    const ownerCall = findOwningCall(minLine, maxLine)
    const hasRunningTool = run.toolUses.some(u => !results.has(u.id) && !pending.has(u.id))
    const isLive =
      !hasFollowingPrimary && (ownerCall ? ownerCall.status === 'in_progress' : calls.length === 0 && hasRunningTool)

    const timestamps = [...run.timestamps]
    if (timestamps.length === 1 && trailingReplyTs != null && trailingReplyTs >= timestamps[0]) {
      timestamps.push(trailingReplyTs)
    }
    const startedAt = timestamps.length ? Math.min(...timestamps) : null
    const endedAt = timestamps.length ? Math.max(...timestamps) : null

    const entries = [...run.entries]
    if (ownerCall && !entries.some(e => e.kind === 'call_header' && e.call.id === ownerCall.id)) {
      const ownerStartMsg = messages.find(m => m.line === ownerCall.first_sequence) ?? entries[0]?.message
      if (ownerStartMsg) entries.unshift({ kind: 'call_header', message: ownerStartMsg, call: ownerCall })
    }

    const finalized: WorkRun = {
      id: run.id,
      anchorLine: run.anchorLine,
      entries,
      lines: run.lines,
      toolUses: run.toolUses,
      stepCount,
      targets: run.targets,
      startedAt,
      endedAt,
      isLive,
      turnIndex: run.turnIndex,
    }
    pushSlot(run.anchorLine, { kind: 'work', run: finalized })

    // Emit any bot-created files or compactions that belonged to lines swallowed inside this work run
    // OUTSIDE the collapsed disclosure so artifacts and dividers are never hidden.
    const sortedLines = [...run.lines].sort((a, b) => a - b)
    for (const line of sortedLines) {
      if (made.has(line) && !placedMadeLines.has(line)) {
        placedMadeLines.add(line)
        pushSlot(run.anchorLine, { kind: 'bot_files', key: `made-${line}`, line, files: made.get(line)! })
      }
      for (const c of compactions) {
        if (c.upto_sequence === line && !placedCompactionIds.has(c.id)) {
          placedCompactionIds.add(c.id)
          pushSlot(run.anchorLine, { kind: 'compaction', key: `compact-${c.id}`, compaction: c })
        }
      }
    }
    for (const item of pendingDeferredAfterRun.splice(0)) {
      pushSlot(run.anchorLine, item.slot)
    }
  }

  const ensureRun = (message: Message, tag: string | number): DraftRun => {
    if (!openRun) {
      openRun = {
        id: `work-${message.line}-${tag}`,
        anchorLine: message.line,
        entries: [],
        lines: new Set([message.line]),
        toolUses: [],
        otherSteps: 0,
        timestamps: [],
        targets: [],
        turnIndex: currentTurnIndex >= 0 ? currentTurnIndex : null,
        hasTrailingReplyTs: null,
      }
    } else {
      openRun.lines.add(message.line)
    }
    if (message.timestamp) {
      const ts = Date.parse(message.timestamp)
      if (!Number.isNaN(ts)) openRun.timestamps.push(ts)
    }
    return openRun
  }

  const hasFollowingAssistantWork = (fromIndex: number): boolean => {
    for (let j = fromIndex + 1; j < messages.length; j++) {
      const next = messages[j]
      if (next.role === 'user') {
        if (next.blocks.every(b => b.type === 'tool_result')) continue
        return false
      }
      return next.blocks.some(
        b =>
          b.type === 'thinking' ||
          b.type === 'context' ||
          (b.type === 'tool_use' && b.name !== REPLY_TOOL && b.name !== INTERIM_TOOL && !pending.has(b.id)),
      )
    }
    return false
  }

  for (let mi = 0; mi < messages.length; mi++) {
    const message = messages[mi]
    const msgTs = message.timestamp ? Date.parse(message.timestamp) : NaN
    const validMsgTs = Number.isNaN(msgTs) ? null : msgTs

    if (voiceBefore.has(message.line) && !placedVoiceLines.has(message.line)) {
      placedVoiceLines.add(message.line)
      if (openRun) finalizeRun(validMsgTs, false)
      pushSlot(message.line, { kind: 'voice', voices: voiceBefore.get(message.line)! })
    }

    if (starts.has(message.line)) {
      finalizeRun(validMsgTs, false)
    }

    const isEvent = message.author?.kind === 'system' || message.provenance?.kind === 'event'
    const isAttributed = !isEvent && Boolean(message.provenance?.kind && message.provenance.origin)
    const resume = resumeReason(message)

    if (isEvent) {
      if (isWakeEventMessage(message) && (openRun || hasFollowingAssistantWork(mi))) {
        const run = ensureRun(message, 'evt')
        if (starts.has(message.line))
          run.entries.push({ kind: 'call_header', message, call: starts.get(message.line)! })
        run.entries.push({ kind: 'event', message })
        run.otherSteps += 1
        continue
      }
      finalizeRun(validMsgTs, true)
      pushSlot(message.line, {
        kind: 'message',
        key: `msg-${message.line}`,
        message,
        turnIndex: null,
        renderMode: 'event',
        partIndices: [],
        showAnchor: true,
        showSentFrom: true,
        showContext: contexts.has(message.line),
        compactions: compactions.filter(c => c.upto_sequence === message.line),
      })
      for (const c of compactions) {
        if (c.upto_sequence === message.line) placedCompactionIds.add(c.id)
      }
      if (made.has(message.line) && !placedMadeLines.has(message.line)) {
        placedMadeLines.add(message.line)
        pushSlot(message.line, {
          kind: 'bot_files',
          key: `made-${message.line}`,
          line: message.line,
          files: made.get(message.line)!,
        })
      }
      continue
    }

    if (isAttributed) {
      finalizeRun(validMsgTs, true)
      pushSlot(message.line, {
        kind: 'message',
        key: `msg-${message.line}`,
        message,
        turnIndex: null,
        renderMode: 'attributed',
        partIndices: [],
        showAnchor: true,
        showSentFrom: true,
        showContext: contexts.has(message.line),
        compactions: compactions.filter(c => c.upto_sequence === message.line),
      })
      for (const c of compactions) {
        if (c.upto_sequence === message.line) placedCompactionIds.add(c.id)
      }
      if (made.has(message.line) && !placedMadeLines.has(message.line)) {
        placedMadeLines.add(message.line)
        pushSlot(message.line, {
          kind: 'bot_files',
          key: `made-${message.line}`,
          line: message.line,
          files: made.get(message.line)!,
        })
      }
      continue
    }

    if (resume !== null && (openRun || hasFollowingAssistantWork(mi))) {
      const run = ensureRun(message, 'res')
      if (starts.has(message.line)) run.entries.push({ kind: 'call_header', message, call: starts.get(message.line)! })
      run.entries.push({ kind: 'resume', message, reason: resume })
      run.otherSteps += 1
      continue
    }

    if (isHumanTurnMessage(message)) {
      finalizeRun(validMsgTs, true)
      currentTurnIndex += 1
      const partIndices: number[] = []
      let seenAttachment = false
      message.blocks.forEach((b, i) => {
        if (b.type === 'attachment') {
          if (!seenAttachment) {
            seenAttachment = true
            partIndices.push(i)
          }
        } else if (b.type === 'text') {
          partIndices.push(i)
        }
      })
      pushSlot(message.line, {
        kind: 'message',
        key: `msg-${message.line}`,
        message,
        turnIndex: currentTurnIndex,
        renderMode: 'parts',
        partIndices,
        showAnchor: true,
        showSentFrom: true,
        showContext: contexts.has(message.line),
        compactions: compactions.filter(c => c.upto_sequence === message.line),
      })
      for (const c of compactions) {
        if (c.upto_sequence === message.line) placedCompactionIds.add(c.id)
      }
      if (made.has(message.line) && !placedMadeLines.has(message.line)) {
        placedMadeLines.add(message.line)
        pushSlot(message.line, {
          kind: 'bot_files',
          key: `made-${message.line}`,
          line: message.line,
          files: made.get(message.line)!,
        })
      }
      continue
    }

    // Pure tool_result message (or assistant / tool / fromThread / standalone resume): process block-by-block.
    if (message.blocks.every(b => b.type === 'tool_result')) {
      const current = getOpenRun()
      if (current) {
        current.lines.add(message.line)
        if (validMsgTs != null) current.timestamps.push(validMsgTs)
      } else {
        if (made.has(message.line) && !placedMadeLines.has(message.line)) {
          placedMadeLines.add(message.line)
          pushSlot(message.line, {
            kind: 'bot_files',
            key: `made-${message.line}`,
            line: message.line,
            files: made.get(message.line)!,
          })
        }
        for (const c of compactions) {
          if (c.upto_sequence === message.line && !placedCompactionIds.has(c.id)) {
            placedCompactionIds.add(c.id)
            pushSlot(message.line, { kind: 'compaction', key: `compact-${c.id}`, compaction: c })
          }
        }
      }
      continue
    }

    let seenAttachmentInMessage = false
    let inlinePartIndices: number[] = []
    let emittedPrimaryInMessage = false
    let addedToWorkInMessage = false

    const flushInline = (suffix: string) => {
      if (!inlinePartIndices.length) return
      pushSlot(message.line, {
        kind: 'message',
        key: `msg-${message.line}-${suffix}`,
        message,
        turnIndex: currentTurnIndex >= 0 ? currentTurnIndex : null,
        renderMode: 'parts',
        partIndices: inlinePartIndices,
        showAnchor: !emittedPrimaryInMessage,
        showSentFrom: !emittedPrimaryInMessage,
        showContext: false,
      })
      emittedPrimaryInMessage = true
      inlinePartIndices = []
    }

    const msgCall = starts.get(message.line)
    let callHeaderAdded = false

    message.blocks.forEach((block, bi) => {
      switch (block.type) {
        case 'thinking':
        case 'context': {
          flushInline(`pre-${bi}`)
          const run = ensureRun(message, bi)
          if (msgCall && !callHeaderAdded) {
            run.entries.push({ kind: 'call_header', message, call: msgCall })
            callHeaderAdded = true
          }
          run.entries.push({ kind: 'block', message, blockIndex: bi, block })
          run.otherSteps += 1
          addedToWorkInMessage = true
          break
        }
        case 'tool_use': {
          if (pending.has(block.id)) {
            // CRITICAL SAFETY RULE: pending human approval MUST stay visible inline outside any collapsed disclosure!
            finalizeRun(validMsgTs, false)
            inlinePartIndices.push(bi)
            break
          }
          if (block.name === REPLY_TOOL || block.name === INTERIM_TOOL) {
            if (results.get(block.id)?.is_error) break
            if (isRevisionUse(block)) {
              const input = block.input as Interim & { update_reply_id?: string }
              const target = input.update_reply_id || input.reply_id || ''
              if (loadedReplies.has(target) || !results.has(block.id)) break
            }
            finalizeRun(validMsgTs, true)
            inlinePartIndices.push(bi)
            break
          }
          flushInline(`pre-${bi}`)
          const run = ensureRun(message, bi)
          if (msgCall && !callHeaderAdded) {
            run.entries.push({ kind: 'call_header', message, call: msgCall })
            callHeaderAdded = true
          }
          run.entries.push({ kind: 'block', message, blockIndex: bi, block })
          run.toolUses.push(block)
          const resMeta = resultTimestamps.get(block.id)
          if (resMeta) {
            run.lines.add(resMeta.line)
            if (resMeta.ts != null) run.timestamps.push(resMeta.ts)
          }
          if (SEND_TOOLS[block.name]) {
            const target = sendToolTarget(block, results.get(block.id), known, cards)
            if (target && !run.targets.includes(target)) run.targets.push(target)
          }
          addedToWorkInMessage = true
          break
        }
        case 'text': {
          if (message.role !== 'user' && echoesReply(block.text, replies)) break
          finalizeRun(validMsgTs, true)
          inlinePartIndices.push(bi)
          break
        }
        case 'attachment': {
          if (seenAttachmentInMessage) break
          seenAttachmentInMessage = true
          // Never swallow attachments inside a collapsed work disclosure.
          finalizeRun(validMsgTs, true)
          inlinePartIndices.push(bi)
          break
        }
        default:
          break
      }
    })

    flushInline('tail')

    if (contexts.has(message.line)) {
      const current = getOpenRun()
      if (emittedPrimaryInMessage) {
        const list = byLine.get(message.line)
        const lastMsgSlot = list ? [...list].reverse().find(s => s.kind === 'message') : undefined
        if (lastMsgSlot && lastMsgSlot.kind === 'message') lastMsgSlot.showContext = true
      } else if (current && addedToWorkInMessage) {
        current.entries.push({ kind: 'context_panel', message, call: contexts.get(message.line)! })
      }
    }

    if (made.has(message.line) && !placedMadeLines.has(message.line)) {
      if (emittedPrimaryInMessage || !openRun) {
        placedMadeLines.add(message.line)
        pushSlot(message.line, {
          kind: 'bot_files',
          key: `made-${message.line}`,
          line: message.line,
          files: made.get(message.line)!,
        })
      }
      // Otherwise finalizeRun() emits it outside the collapsed WorkRun!
    }

    for (const c of compactions) {
      if (c.upto_sequence === message.line && !placedCompactionIds.has(c.id)) {
        if (emittedPrimaryInMessage) {
          placedCompactionIds.add(c.id)
          const list = byLine.get(message.line)
          const lastMsgSlot = list ? [...list].reverse().find(s => s.kind === 'message') : undefined
          if (lastMsgSlot && lastMsgSlot.kind === 'message') {
            lastMsgSlot.compactions = [...(lastMsgSlot.compactions ?? []), c]
          }
        } else if (!openRun) {
          placedCompactionIds.add(c.id)
          pushSlot(message.line, { kind: 'compaction', key: `compact-${c.id}`, compaction: c })
        }
      }
    }
  }

  finalizeRun(null, false)
  return byLine
}
