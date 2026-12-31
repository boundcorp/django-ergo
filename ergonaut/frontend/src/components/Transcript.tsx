import { Fragment, createContext, useContext, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react'
import { Transcript as ChatTranscript, type RenderMessage, type RenderPart } from '@ergo/chat-ui'
import { useLocation, useNavigate } from 'react-router-dom'
import type {
  AttachmentFile,
  Block,
  Call,
  Compaction,
  Message,
  MessageIdentity,
  MessageTagDef,
  RealtimeVoiceSession,
  SentCard,
  Worker,
} from '../api'
import { api } from '../api'
import { adapterMeta, toChatMessages } from '../chatAdapter'
import { DirectoryContext } from './BotIcon'
import Markdown from './Markdown'
import { ThreadCard, ThreadLink, linkThreads } from './Threads'
import { WorkerBadges } from './WorkerBadges'
import { ToolCard, copyText } from './ToolCard'
import { pretty, resultText } from '../toolFormat'
import { clock } from '../time'
import { linkedLine, messageAnchor, messageLink } from '../messageLink'
import { contextPlacement } from '../contextPlacement'
import { eventSummary } from '../eventSummary'
import { ContextPanel, CompactionDivider } from './ContextPanel'
import { AttachmentView, MediaGallery, isAudio, resolveFiles } from './MediaGallery'
import type { MediaItem } from './MediaGallery'
import { VoiceSessionCard } from './VoiceSessionCard'
import {
  INTERIM_TOOL,
  REPLY_TOOL,
  SEND_TOOLS,
  THREAD_TOOLS,
  WORKER_TOOLS,
  buildCalmLayout,
  echoesReply,
  fromThread,
  isHumanTurnMessage,
  isRevisionUse,
  objectValue,
  shortId,
  textValue,
  workRunLabel,
  type Interim,
  type ToolResult,
  type ToolUse,
  type WorkEntry,
  type WorkRun,
} from '../calmTranscript'

export { AttachmentView, isAudio }

// What the transcript knows about the chat's delegated work (from the session API).
type Delegated = {
  cards: Map<string, SentCard> // by thread message id
  workers: Map<string, Worker> // by worker id
  known: Map<string, string> // chat id -> title, for links in the text
}
const DelegatedContext = createContext<Delegated>({ cards: new Map(), workers: new Map(), known: new Map() })

// The chat being shown, so each message's label can link to it.
const SessionContext = createContext('')
// The chat's files, so a reply's attachments (ids or filenames) can be found.
const FilesContext = createContext<AttachmentFile[]>([])

// Long runs of tool calls show their last few; the rest fold into a "+N more" row.
const VISIBLE_CALLS = 3

type FoldRow = { key: string; hidden: number; summary: string; open: boolean }
type Folds = {
  hidden: Set<string> // tool call ids folded away
  folded: Set<string> // tool call ids in a fold (shown as one-line rows when it's open)
  rows: Map<string, FoldRow> // by the id of the run's first call: where its "+N more" row goes
  durations: Map<string, number> // tool call id -> ms until its result
  toggle: (key: string) => void
  workerRuns: Map<string, ToolUse[]> // by the id of a run's first worker start: the run's starts
  inWorkerRun: Set<string> // later starts of a run, drawn with its first
}
const FoldContext = createContext<Folds>({
  hidden: new Set(),
  folded: new Set(),
  rows: new Map(),
  durations: new Map(),
  toggle: () => {},
  workerRuns: new Map(),
  inWorkerRun: new Set(),
})

/** "penpot_apply ×12, penpot_render ×4": the commonest tools in a fold. */
function foldSummary(names: string[]): string {
  const counts = new Map<string, number>()
  for (const name of names) counts.set(name, (counts.get(name) ?? 0) + 1)
  const top = [...counts.entries()].sort((a, b) => b[1] - a[1])
  const shown = top.slice(0, 3).map(([name, n]) => (n > 1 ? `${name} ×${n}` : name))
  return shown.join(', ') + (top.length > 3 ? ', …' : '')
}

/** Worker starts that follow each other (results between them don't count) form one run, shown
 *  as one line of badges where the first start was. Anything else in between breaks the run. */
function workerStartRuns(messages: Message[], starts: Map<number, Call>): Pick<Folds, 'workerRuns' | 'inWorkerRun'> {
  const workerRuns = new Map<string, ToolUse[]>()
  const inWorkerRun = new Set<string>()
  let run: ToolUse[] = []
  const close = () => {
    if (run.length) workerRuns.set(run[0].id, run)
    for (const use of run.slice(1)) inWorkerRun.add(use.id)
    run = []
  }
  for (const message of messages) {
    if (starts.has(message.line)) close()
    for (const block of message.blocks) {
      if (block.type === 'tool_use' && WORKER_TOOLS.has(block.name)) run.push(block)
      else if (block.type !== 'tool_result' && block.type !== 'thinking' && block.type !== 'context') close()
    }
  }
  close()
  return { workerRuns, inWorkerRun }
}

/** Split each turn's tool calls into runs (broken by text, a reply, a user message or a new turn)
 *  and fold all but the last few of each. Calls waiting on approval, failed calls, and cards for
 *  work sent elsewhere always stay in view. */
function foldRuns(
  messages: Message[],
  results: Map<string, ToolResult>,
  pending: Set<string>,
  starts: Map<number, Call>,
  replies: string[],
  open: Set<string>,
): Pick<Folds, 'hidden' | 'folded' | 'rows'> {
  const hidden = new Set<string>()
  const folded = new Set<string>()
  const rows = new Map<string, FoldRow>()
  let run: ToolUse[] = []
  const close = () => {
    const pinned = (use: ToolUse) =>
      pending.has(use.id) || !!results.get(use.id)?.is_error || !!THREAD_TOOLS[use.name] || WORKER_TOOLS.has(use.name)
    const foldable = run.filter(use => !pinned(use)).slice(0, -VISIBLE_CALLS)
    if (foldable.length) {
      const key = run[0].id
      const isOpen = open.has(key)
      rows.set(key, { key, hidden: foldable.length, summary: foldSummary(foldable.map(u => u.name)), open: isOpen })
      for (const use of foldable) folded.add(use.id)
      if (!isOpen) for (const use of foldable) hidden.add(use.id)
    }
    run = []
  }
  for (const message of messages) {
    if (starts.has(message.line)) close()
    for (const block of message.blocks) {
      if (block.type === 'tool_use') {
        if (block.name === REPLY_TOOL || block.name === INTERIM_TOOL) close()
        else run.push(block)
      } else if (block.type === 'text') {
        if (message.role !== 'user' && echoesReply(block.text, replies)) continue
        close()
      } else if (block.type === 'attachment') {
        close()
      }
    }
  }
  close()
  return { hidden, folded, rows }
}

/** How long each tool call took: from its message to its result's. */
function toolDurations(messages: Message[]): Map<string, number> {
  const called = new Map<string, number>()
  const durations = new Map<string, number>()
  for (const message of messages) {
    const at = message.timestamp ? Date.parse(message.timestamp) : NaN
    for (const block of message.blocks) {
      if (block.type === 'tool_use' && !Number.isNaN(at)) called.set(block.id, at)
      if (block.type === 'tool_result' && !Number.isNaN(at) && called.has(block.tool_use_id))
        durations.set(block.tool_use_id, at - called.get(block.tool_use_id)!)
    }
  }
  return durations
}

function FoldToggle({ row }: { row: FoldRow }) {
  const { toggle } = useContext(FoldContext)
  return (
    <button
      className="flex w-full items-center gap-2 rounded-control border border-dashed border-stroke px-2.5 py-1 text-left text-xs text-muted hover:border-accent hover:text-ink"
      onClick={() => toggle(row.key)}
    >
      <span className="w-3 text-center">{row.open ? '−' : '+'}</span>
      <span className="shrink-0 font-medium">
        {row.open ? `Hide ${row.hidden} earlier calls` : `${row.hidden} more call${row.hidden > 1 ? 's' : ''}`}
      </span>
      {!row.open && <span className="truncate font-mono">{row.summary}</span>}
    </button>
  )
}

/** A tool result's JSON object, if it is one. */
function resultJson(result?: ToolResult): Record<string, unknown> | null {
  if (!result || result.is_error) return null
  try {
    const value = JSON.parse(resultText(result.content))
    return value && typeof value === 'object' ? value : null
  } catch {
    return null
  }
}

// Helper functions (objectValue, textValue, shortId) imported from ../calmTranscript.

function Preview({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false)
  return (
    <div className="text-xs text-muted">
      <div className={`whitespace-pre-wrap [overflow-wrap:anywhere] ${expanded ? '' : 'line-clamp-2'}`}>{text}</div>
      <button
        type="button"
        className="min-h-10 text-accent hover:underline sm:min-h-6"
        aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}
      >
        {expanded ? 'Show less' : 'Show more'}
      </button>
    </div>
  )
}

/** Messaging results changed shape over time; only link an input when it is an actual session id. */
function MessagingCall({ use, result, pending }: { use: ToolUse; result?: ToolResult; pending: boolean }) {
  const { cards, known } = useContext(DelegatedContext)
  const current = useContext(SessionContext)
  const { durations } = useContext(FoldContext)
  const args = objectValue(use.input)
  const raw = result ? resultText(result.content) : ''
  let parsed: unknown = raw
  try {
    parsed = JSON.parse(raw)
  } catch {
    // Older resolve/archive results are plain text.
  }
  const data = objectValue(parsed)
  const list = Array.isArray(parsed) ? parsed : null
  const inputId = textValue(args.thread_id) || textValue(args.thread)
  const ownResolve = use.name === 'ergo_thread_resolve' && !inputId
  const id =
    textValue(data.session_id) ||
    textValue(data.thread_id) ||
    (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(inputId) ? inputId : '') ||
    (ownResolve ? current : '')
  const title =
    textValue(data.title) ||
    textValue(data.forwarded_to) ||
    textValue(data.sent_to) ||
    textValue(data.thread) ||
    known.get(id) ||
    shortId(inputId) ||
    (ownResolve ? 'This thread' : shortId(id))
  const bot = textValue(data.bot) || textValue(args.bot)
  const labels: Record<string, string> = {
    ergo_thread_send: 'Send message',
    ergo_message_up: 'Message up',
    ergo_thread_forward: 'Forward message',
    ergo_thread_list: 'List chats and threads',
    ergo_thread_resolve: 'Resolve thread',
    ergo_thread_archive: 'Resolve thread',
    ergo_thread_stop: 'Stop thread',
    ergo_bot_list: 'List available bots',
  }
  if (use.name === 'ergo_thread_send' && args.thread === 'new') labels.ergo_thread_send = 'Started thread'
  else if (use.name === 'ergo_thread_send') labels.ergo_thread_send = 'Messaged'
  if (use.name === 'ergo_thread_forward') labels.ergo_thread_forward = 'Forwarded to'
  if (use.name === 'ergo_thread_resolve' || use.name === 'ergo_thread_archive') labels[use.name] = 'Resolved'
  if (use.name === 'ergo_thread_stop') labels.ergo_thread_stop = 'Stopped'
  if (use.name === 'ergo_thread_list') labels.ergo_thread_list = 'Listed threads'
  if (!result || pending || result.is_error) {
    labels.ergo_thread_send = 'Send message'
    labels.ergo_thread_forward = 'Forward message'
    labels.ergo_thread_resolve = 'Resolve thread'
    labels.ergo_thread_archive = 'Resolve thread'
    labels.ergo_thread_stop = 'Stop thread'
  }
  const card = SEND_TOOLS[use.name] ? cards.get(textValue(data.message_id)) : undefined
  const handled = textValue(data.status) === 'queued' && !!card && card.status !== 'queued'
  const status = handled ? '' : textValue(data.status)
  const state = pending
    ? 'Needs approval'
    : !result
      ? 'Running'
      : result.is_error
        ? 'Failed'
        : status || handled
          ? ''
          : 'Done'
  const message = textValue(args.message)
  const plain = typeof parsed === 'string' ? parsed : ''
  return (
    <div className="w-full min-w-0 space-y-1 rounded-card border border-stroke bg-surface px-3 py-2 text-sm">
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <span className="font-medium">{labels[use.name]}</span>
        {title && (id ? <ThreadLink id={id}>{title}</ThreadLink> : <span className="text-muted">{title}</span>)}
        {bot && !title.startsWith(`${bot} ·`) && <span className="text-xs text-muted">{bot}</span>}
        {(state || status) && (
          <span className={`text-xs ${result?.is_error ? 'text-danger' : 'text-muted'}`}>
            {state || status.replace(/_/g, ' ')}
          </span>
        )}
      </div>
      {!handled && typeof data.queue_position === 'number' && (
        <div className="text-xs text-muted">Queue position {data.queue_position}</div>
      )}
      {typeof data.stopped_running_turn === 'boolean' && (
        <div className="text-xs text-muted">
          {data.stopped_running_turn ? 'Running turn stopped' : 'No running turn stopped'}
        </div>
      )}
      {typeof data.cancelled_messages === 'number' && (
        <div className="text-xs text-muted">
          {data.cancelled_messages} queued message{data.cancelled_messages === 1 ? '' : 's'} cancelled
        </div>
      )}
      {typeof data.interrupted === 'boolean' && (
        <div className="text-xs text-muted">
          {data.interrupted ? 'Running turn interrupted' : 'Running turn not interrupted'}
        </div>
      )}
      {message && <Preview text={message} />}
      {textValue(args.note) && <Preview text={`Note: ${textValue(args.note)}`} />}
      {textValue(args.summary) && <Preview text={`Summary: ${textValue(args.summary)}`} />}
      {result?.is_error && raw && (
        <div className="whitespace-pre-wrap text-xs text-danger [overflow-wrap:anywhere]">
          {textValue(data.error) || plain || raw}
        </div>
      )}
      {!result?.is_error &&
        plain &&
        ['ergo_bot_list', 'ergo_thread_resolve', 'ergo_thread_archive'].includes(use.name) && (
          <div className="whitespace-pre-wrap text-xs text-muted [overflow-wrap:anywhere]">{plain}</div>
        )}
      {list &&
        (list.length ? (
          <ul className="space-y-1">
            {list.map((item, index) => {
              const row = objectValue(item)
              const rowId = textValue(row.session_id) || textValue(row.id)
              const rowTitle = textValue(row.title) || textValue(row.thread) || rowId
              return (
                <li key={`${rowId}-${index}`} className="flex flex-wrap items-baseline gap-2 text-xs">
                  {rowId ? <ThreadLink id={rowId}>{rowTitle}</ThreadLink> : <span>{rowTitle || pretty(item)}</span>}
                  {textValue(row.bot) && <span className="text-muted">{textValue(row.bot)}</span>}
                  {textValue(row.status) && (
                    <span className="text-muted">{textValue(row.status).replace(/_/g, ' ')}</span>
                  )}
                  {row.you_are_here === true && <span className="text-muted">You are here</span>}
                  {typeof row.open_requests === 'number' && (
                    <span className="text-muted">
                      {row.open_requests} open request{row.open_requests === 1 ? '' : 's'}
                    </span>
                  )}
                </li>
              )
            })}
          </ul>
        ) : (
          <div className="text-xs text-muted">No chats or threads found.</div>
        ))}
      {card && <ThreadCard card={card} />}
      <details className="text-xs text-muted">
        <summary className="cursor-pointer py-1">Tool details</summary>
        <ToolCard use={use} result={result} pending={pending} duration={durations.get(use.id)} />
      </details>
    </div>
  )
}

/**
 * Worker starts in a row: the workers they started as badges side by side on one line (each
 * opens its terminal), never a full-width row each. A start whose worker isn't known yet shows
 * as its tool call.
 */
function WorkerRun({
  uses,
  results,
  pending,
}: {
  uses: ToolUse[]
  results: Map<string, ToolResult>
  pending: Set<string>
}) {
  const { workers } = useContext(DelegatedContext)
  const started: Worker[] = []
  const unknown: ToolUse[] = []
  for (const use of uses) {
    const data = resultJson(results.get(use.id))
    const worker = data && (workers.get(String(data.id ?? '')) ?? (data.title && data.status ? (data as Worker) : null))
    if (worker && !started.some(w => w.id === worker.id)) started.push(worker)
    else if (!worker) unknown.push(use)
  }
  return (
    <>
      {!!started.length && (
        <div className="relative flex h-7 min-w-0 items-center gap-1.5" data-testid="worker-run">
          <WorkerBadges workers={started} />
        </div>
      )}
      {unknown.map(use => (
        <ToolCall key={use.id} use={use} result={results.get(use.id)} pending={pending.has(use.id)} />
      ))}
    </>
  )
}

const HoistedToolImagesContext = createContext(false)

/** A tool call: a card for work sent to another chat, otherwise the call itself. */
function ToolCall({ use, result, pending }: { use: ToolUse; result?: ToolResult; pending: boolean }) {
  const { durations, folded } = useContext(FoldContext)
  const imagesHoisted = useContext(HoistedToolImagesContext)
  if (THREAD_TOOLS[use.name]) return <MessagingCall use={use} result={result} pending={pending} />
  return (
    <>
      <ToolCard
        use={use}
        result={result}
        pending={pending}
        duration={durations.get(use.id)}
        compact={folded.has(use.id)}
      />
      {!imagesHoisted && <ToolImages result={result} />}
    </>
  )
}

/** Bot text with the chats it names (by id) as links. */
function BotMarkdown({ text }: { text: string }) {
  const { known } = useContext(DelegatedContext)
  return <Markdown text={known.size ? linkThreads(text, known) : text} />
}

type Revision = { reply: Reply; message: Message; id: string; revision?: number }

function receipt(
  result: ToolResult | undefined,
): { reply_id?: string; revision?: number; already_applied?: boolean } | null {
  if (!result || result.is_error) return null
  const text = Array.isArray(result.content)
    ? result.content.map(part => (part as { text?: string })?.text ?? '').join('')
    : String(result.content ?? '')
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

/** Accepted revisions of each reply, by the reply's id, in transcript order. Only the server's
 *  receipts count: an update the server refused, or one still running, changes nothing. */
export function replyRevisions(messages: Message[], results: Map<string, ToolResult>): Map<string, Revision[]> {
  const revisions = new Map<string, Revision[]>()
  const add = (target: string | undefined, revision: Revision) => {
    if (!target) return
    const prior = revisions.get(target) ?? []
    // A final retry can succeed with already_applied on the server. Its expected
    // revision still identifies the same version; do not invent another one.
    if (revision.revision != null && prior.some(r => r.revision === revision.revision)) return
    revisions.set(target, [...prior, revision])
  }
  for (const message of messages)
    for (const block of message.blocks) {
      if (block.type !== 'tool_use') continue
      const input = (block.input ?? {}) as Interim & { update_reply_id?: string; update_revision?: number }
      if (block.name === INTERIM_TOOL && input.action === 'update') {
        const ok = receipt(results.get(block.id))
        if (ok && !ok.already_applied) add(ok.reply_id, { reply: input, message, id: block.id, revision: ok.revision })
      } else if (block.name === REPLY_TOOL && input.update_reply_id) {
        const result = results.get(block.id)
        if (result && !result.is_error)
          add(input.update_reply_id, {
            reply: input,
            message,
            id: block.id,
            revision: typeof input.update_revision === 'number' ? input.update_revision + 1 : undefined,
          })
      }
    }
  return revisions
}

/** A call that shows as a reply bubble: send_reply, or an interim reply that appends. */
function isReplyUse(block: Block): block is ToolUse {
  return (
    block.type === 'tool_use' &&
    ((block.name === REPLY_TOOL && !(block.input as { update_reply_id?: string })?.update_reply_id) ||
      (block.name === INTERIM_TOOL && (block.input as Interim)?.action === 'append'))
  )
}

// A file in the chat: images as a thumbnail, audio as a player, anything else as a chip.

type AttachmentBlock = Extract<Block, { type: 'attachment' }>

function blockItem(block: AttachmentBlock): MediaItem {
  return { id: block.id, label: block.label, kind: block.kind, media_type: block.media_type }
}

/** A message's files together (a gallery when there are several), where its first file was. */
function attachmentGroups(blocks: Block[]): Map<number, MediaItem[]> {
  const groups = new Map<number, MediaItem[]>()
  const first = blocks.findIndex(b => b.type === 'attachment')
  if (first >= 0) groups.set(first, blocks.filter((b): b is AttachmentBlock => b.type === 'attachment').map(blockItem))
  return groups
}

type ImageRef = { type: 'image_ref'; attachment_id?: string; name?: string; media_type?: string }

// Images a tool returned (django_ergo.conversation.images): stored as image_ref items in its result.
function imageRefs(content: unknown): ImageRef[] {
  if (!Array.isArray(content)) return []
  return content.filter(
    (part): part is ImageRef => !!part && typeof part === 'object' && (part as ImageRef).type === 'image_ref',
  )
}

/** Ids of the files the transcript already shows: sent with a message, or returned by a tool. */
function shownFileIds(messages: Message[]): Set<string> {
  const ids = new Set<string>()
  for (const message of messages)
    for (const block of message.blocks) {
      if (block.type === 'attachment' && block.id) ids.add(block.id)
      if (block.type === 'tool_result')
        for (const ref of imageRefs(block.content)) if (ref.attachment_id) ids.add(ref.attachment_id)
    }
  return ids
}

/** Files a bot made (ergo_attachments_create, orca_attach, …), keyed by the last message written before each. */
function placeFiles(messages: Message[], files: AttachmentFile[], complete: boolean): Map<number, AttachmentFile[]> {
  const shown = shownFileIds(messages)
  // Files a reply attached show in its bubble, not again where they were made.
  const attached = messages.flatMap(m =>
    m.blocks.flatMap(b =>
      b.type === 'tool_use' && (b.name === REPLY_TOOL || b.name === INTERIM_TOOL)
        ? replySuggestions((b.input as Reply)?.attachments)
        : [],
    ),
  )
  for (const item of resolveFiles(attached, files)) if (item.id) shown.add(item.id)
  const placed = new Map<number, AttachmentFile[]>()
  const stamped = messages.filter(m => m.timestamp)
  // Only part of a long chat is loaded: files from before it wait until it is.
  const loadedFrom = !complete && stamped.length ? Date.parse(stamped[0].timestamp!) : -Infinity
  for (const file of files) {
    if (file.source !== 'bot' || file.message_sequence != null || file.archived_at || file.shared_from) continue
    if (shown.has(file.id)) continue
    const created = Date.parse(file.created_at)
    if (created < loadedFrom) continue
    let line = messages.length ? messages[messages.length - 1].line : -1
    const after = stamped.find(m => Date.parse(m.timestamp!) > created)
    if (after) {
      const index = messages.indexOf(after)
      line = index > 0 ? messages[index - 1].line : -1
    }
    placed.set(line, [...(placed.get(line) ?? []), file])
  }
  // Collect PRs across the whole turn while leaving other files in place.
  const turns = messages.filter(isHumanTurnMessage).map(m => m.line)
  const groups = new Map<number, { line: number; files: AttachmentFile[] }>()
  for (const [line, list] of placed) {
    const prs = list.filter(file => file.link)
    if (!prs.length) continue
    const turn = [...turns].reverse().find(start => start <= line) ?? -1
    const group = groups.get(turn) ?? { line, files: [] }
    group.line = Math.max(group.line, line)
    group.files.push(...prs)
    groups.set(turn, group)
    const rest = list.filter(file => !file.link)
    if (rest.length) placed.set(line, rest)
    else placed.delete(line)
  }
  for (const group of groups.values()) placed.set(group.line, [...(placed.get(group.line) ?? []), ...group.files])
  for (const list of placed.values()) list.sort((a, b) => a.created_at.localeCompare(b.created_at))
  return placed
}

export function BotFiles({ files }: { files: AttachmentFile[] }) {
  const [expanded, setExpanded] = useState(false)
  const prs = files.filter(file => file.link)
  const other = files.filter(file => !file.link)
  const openCount = prs.filter(file => file.link?.state === 'open' || file.link?.state === 'draft').length
  return (
    <div className="mt-2 space-y-2">
      {!!other.length && (
        <MediaGallery
          items={other.map(file => ({
            id: file.id,
            label: file.filename,
            kind: file.kind,
            media_type: file.media_type,
            note: 'made by the bot',
          }))}
        />
      )}
      {!!prs.length && (
        <div>
          <button
            type="button"
            aria-expanded={expanded}
            onClick={() => setExpanded(v => !v)}
            className="rounded-full border border-stroke px-2 py-1 text-xs text-muted"
          >
            ⑂ {prs.length} {prs.length === 1 ? 'PR' : 'PRs'}
            {openCount ? ` · ${openCount} open` : ''} {expanded ? '▾' : '▸'}
          </button>
          {expanded && (
            <MediaGallery items={prs.map(file => ({ id: file.id, label: file.filename, link: file.link }))} />
          )}
        </div>
      )}
    </div>
  )
}

type Reply = { type?: string; text?: string; suggestions?: string[]; attachments?: unknown }

// The input is what the model sent, which may not match the schema
// (suggestions as a JSON string, say), so don't trust its shape.
export function replySuggestions(value: unknown): string[] {
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value)
    } catch {
      return []
    }
  }
  return Array.isArray(value) ? value.map(String) : []
}

function ReplyBubble({
  reply: original,
  message,
  revisions = [],
  replyId,
  note,
}: {
  reply: Reply
  message: Message
  revisions?: Revision[]
  replyId?: string
  note?: string
}) {
  // A revised reply shows its latest version where the original was; earlier ones stay a click away.
  const latest = revisions.length ? revisions[revisions.length - 1] : null
  const reply = latest?.reply ?? original
  const suggestions = replySuggestions(reply.suggestions)
  const files = useContext(FilesContext)
  const attached = replySuggestions(reply.attachments)
  const earlier = [{ reply: original, message, id: replyId ?? '' }, ...revisions.slice(0, -1)]
  return (
    <div className="max-w-[85%] rounded-card border border-stroke bg-surface px-4 py-3" data-reply-id={replyId}>
      <RoleLabel who="Assistant" timestamp={message.timestamp} line={message.line} />
      {note && <div className="mb-1 text-xs text-muted">{note}</div>}
      {reply.type === 'question' && <div className="mb-1 text-xs font-medium text-amber-600">Question</div>}
      <BotMarkdown text={reply.text ?? ''} />
      {latest && (
        <details className="reply-revisions mt-2 text-xs text-muted">
          <summary className="cursor-pointer">
            Updated{latest.message.timestamp ? ` ${clock(latest.message.timestamp)}` : ''} · {earlier.length} earlier{' '}
            {earlier.length === 1 ? 'version' : 'versions'}
          </summary>
          <ol className="mt-1 flex flex-col gap-1">
            {earlier.map((version, i) => (
              <li key={version.id || i} className="border-l-2 border-stroke pl-2">
                <BotMarkdown text={version.reply.text ?? ''} />
                {!!replySuggestions(version.reply.attachments).length && (
                  <MediaGallery items={resolveFiles(replySuggestions(version.reply.attachments), files)} />
                )}
              </li>
            ))}
          </ol>
        </details>
      )}
      {!!attached.length && (
        <div className="mt-2">
          <MediaGallery items={resolveFiles(attached, files)} />
        </div>
      )}
      {!!suggestions.length && (
        <div className="reply-suggestions mt-1 text-xs text-zinc-500">Suggested: {suggestions.join(' · ')}</div>
      )}
    </div>
  )
}

// echoesReply imported from ../calmTranscript.

// "YOU · 10:42 🔗": who wrote a message, when, and a link to it.
function RoleLabel({
  who,
  timestamp,
  line,
  author,
}: {
  who: string
  timestamp: string | null
  line?: number
  author?: Message['author']
}) {
  return (
    <div className="mb-1 font-mono text-[11px] font-semibold tracking-wide text-mint uppercase">
      {author?.kind === 'telegram_user' && <AuthorAvatar author={author as MessageIdentity} />}
      {who}
      {line == null ? timestamp && ` · ${clock(timestamp)}` : <MessageLink line={line} timestamp={timestamp} />}
    </div>
  )
}

/** A Telegram author's profile photo, before their name; nothing when they have none. */
function AuthorAvatar({ author }: { author: MessageIdentity }) {
  const [missing, setMissing] = useState(false)
  if (author.kind !== 'telegram_user' || missing) return null
  return (
    <img
      src={api.avatarUrl(author)}
      alt=""
      loading="lazy"
      onError={() => setMissing(true)}
      className="mr-1.5 inline-block h-5 w-5 rounded-full object-cover align-[-5px]"
    />
  )
}

/** " · 10:42 🔗": the time, then a link icon that copies the message's link (/s/<id>#m-<line>) and jumps there. */
function MessageLink({ line, timestamp }: { line: number; timestamp: string | null }) {
  const sessionId = useContext(SessionContext)
  const navigate = useNavigate()
  const [copied, setCopied] = useState(false)
  const timer = useRef<number | undefined>(undefined)
  const time = timestamp ? ` · ${clock(timestamp)}` : ''
  if (!sessionId) return time
  const anchor = messageAnchor(line)
  return (
    <>
      {time}
      <a
        href={`#${anchor}`}
        className="message-link ml-1.5 inline-flex align-[-2px] text-muted opacity-60 hover:text-ink hover:opacity-100 focus-visible:opacity-100"
        title="Copy a link to this message"
        aria-label="Copy a link to this message"
        onClick={async e => {
          e.preventDefault()
          navigate({ hash: anchor }, { replace: true })
          await copyText(messageLink(sessionId, line))
          setCopied(true)
          window.clearTimeout(timer.current)
          timer.current = window.setTimeout(() => setCopied(false), 1500)
        }}
      >
        <LinkIcon />
      </a>
      {copied && <span className="ml-1.5 normal-case text-muted">Link copied</span>}
    </>
  )
}

function LinkIcon() {
  return (
    <svg
      width="12"
      height="12"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2.25"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
      <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
    </svg>
  )
}

function authorLabel(message: Message): string {
  const author = message.author
  if (!author?.kind) return message.role === 'user' ? 'You' : 'Assistant'
  const marker = author.kind === 'telegram_user' ? ' · Telegram' : author.kind === 'bot' ? ' · Bot' : ''
  return `${author.display_name || author.ref}${marker}`
}

/** Structured attribution is presentation data, never part of the verbatim message body. */
function AttributedMessage({ message }: { message: Message }) {
  const provenance = message.provenance!
  // Files sent with the message and files shared with it, as one gallery.
  const sent = [...attachmentGroups(message.blocks).values()].flat()
  const shared = [
    ...sent,
    ...(provenance.attachments ?? [])
      .filter(file => !sent.some(item => item.id === file.id))
      .map(file => ({ id: file.id, label: file.filename, media_type: file.media_type })),
  ]
  const origin = provenance.origin!
  const forwarder = provenance.forwarded_by
  return (
    <div className="min-w-0 max-w-[85%] self-start rounded-card border border-teal/40 bg-teal-tint px-4 py-3 text-sm text-ink">
      <div className="mb-2 min-w-0 whitespace-normal break-words text-xs text-teal-700 dark:text-teal-300 [&_a]:min-w-0 [&_a]:max-w-full [&_a]:break-all">
        <div className="font-semibold">
          {authorLabel(message)}
          <MessageLink line={message.line} timestamp={message.timestamp} />
        </div>
        <div>
          {provenance.kind === 'forwarded' ? 'Forwarded from ' : `${provenance.kind} from `}
          <ThreadLink id={origin.session_id}>{origin.label}</ThreadLink>
        </div>
        {forwarder && (
          <div>
            Forwarded by {forwarder.display_name || forwarder.ref}
            {forwarder.session_id && (
              <>
                {' '}
                · <ThreadLink id={forwarder.session_id}>{forwarder.label || forwarder.display_name}</ThreadLink>
              </>
            )}
          </div>
        )}
        {origin.timestamp && (
          <time dateTime={origin.timestamp} title={origin.timestamp}>
            Original time · {clock(origin.timestamp)}
          </time>
        )}
      </div>
      {provenance.note && (
        <div className="mb-3 whitespace-pre-wrap break-words border-b border-teal/20 pb-2">
          <span className="text-xs font-medium text-teal-700 dark:text-teal-300">Forwarding note</span>
          <div>{provenance.note}</div>
        </div>
      )}
      <div className="min-w-0 break-words">
        {message.blocks.map((block, i) => (block.type === 'text' ? <Markdown key={i} text={block.text} /> : null))}
      </div>
      {!!shared.length && (
        <div className="mt-3 min-w-0 break-all">
          <MediaGallery items={shared} />
        </div>
      )}
    </div>
  )
}

/** A long event (such as a worker's full result) shows its summary; the full text is one click away. */
function EventText({ text }: { text: string }) {
  const summary = eventSummary(text)
  if (summary === null) return <Markdown text={text} />
  return (
    <>
      <Markdown text={summary} />
      <details className="mt-2">
        <summary className="cursor-pointer text-xs text-muted hover:text-ink">Show full text</summary>
        <div className="mt-2">
          <Markdown text={text} />
        </div>
      </details>
    </>
  )
}

/** Automated input is not a human message, even when its provider role is user. */
function EventMessage({ message }: { message: Message }) {
  const author = message.author
  const source = author?.kind === 'system' ? author.display_name || author.ref : 'System'
  const groups = attachmentGroups(message.blocks)
  return (
    <aside
      aria-label={`Automated event from ${source}`}
      className="min-w-0 max-w-[85%] self-start rounded-card border border-stroke border-dashed bg-surface px-4 py-3 text-sm text-ink"
    >
      <RoleLabel who={`${source} · Event`} timestamp={message.timestamp} line={message.line} />
      <div className="mb-2 text-xs text-muted">Automated notification, not a message from the user.</div>
      <div className="min-w-0 break-words">
        {message.blocks.map((block, i) =>
          block.type === 'text' ? (
            <EventText key={i} text={block.text} />
          ) : block.type === 'attachment' ? (
            groups.has(i) && <MediaGallery key={i} items={groups.get(i)!} />
          ) : null,
        )}
      </div>
    </aside>
  )
}

/** A "context" block is a toggle; each one keeps its own open state. */
function ContextToggle({ text }: { text: string }) {
  const [show, setShow] = useState(false)
  return (
    <button className="text-xs text-zinc-400 underline" onClick={() => setShow(!show)}>
      {show ? <pre className="whitespace-pre-wrap text-left">{text}</pre> : 'context'}
    </button>
  )
}

type PartEnv = {
  calm: boolean
  results: Map<string, ToolResult>
  pending: Set<string>
  replies: string[]
  revisions: Map<string, Revision[]>
  loadedReplies: Set<string>
}

/**
 * One Ergonaut block as the card it has always been. The package calls this for every part (`renderPart`);
 * `null` hides the part (an echoed reply, a call folded away), so nothing here falls back to the package default.
 */
function renderBlock(message: Message, block: Block, blocks: Block[], env: PartEnv, folds: Folds): ReactNode {
  const { results, pending, replies, revisions, loadedReplies } = env
  const { hidden, rows } = folds
  const user = message.role === 'user'
  switch (block.type) {
    case 'text': {
      if (!user && echoesReply(block.text, replies)) return null
      const from = user && !message.author?.kind ? fromThread(block.text) : null
      // Resume's note to the model (see api/bots.py RESUME_NOTE) reads as a divider, not a message.
      const resumed = user ? /^\[Resume\] Your last turn stopped before it finished \((.*?)\)\./.exec(block.text) : null
      if (resumed)
        return (
          <div className="self-center text-xs text-zinc-500" title={block.text}>
            ↻ Resumed after: {resumed[1]}
          </div>
        )
      if (from?.kind === 'reply')
        // A reply to work this chat sent: one row to open; the card above has its status.
        return (
          <details className="group w-full max-w-[85%] self-start rounded-card border border-teal/40 bg-teal-tint px-3 py-2">
            <summary className="flex cursor-pointer list-none items-center gap-2 text-xs text-teal-700 dark:text-teal-300">
              <span className="transition-transform group-open:rotate-90">▸</span>
              <span className="font-medium">↩ Reply from {from.who}</span>
              {from.about && <span className="truncate opacity-80">· re “{from.about}”</span>}
            </summary>
            <div className="mt-2 text-sm">
              <BotMarkdown text={from.body} />
            </div>
          </details>
        )
      if (from)
        return (
          <div className="max-w-[85%] self-start rounded-card border border-teal/40 bg-teal-tint px-4 py-3">
            <div className="mb-1 text-xs font-medium text-teal-700 dark:text-teal-300">
              {from.kind === 'report' ? 'Report from' : '✉ message from'} {from.who}
              {from.about && <span className="font-normal text-teal-600/80"> · re “{from.about}”</span>}
            </div>
            <BotMarkdown text={from.body} />
          </div>
        )
      return user ? (
        <div className="max-w-[85%] rounded-card border border-accent/20 bg-indigo-tint px-4 py-3 text-ink">
          <RoleLabel
            who={authorLabel(message)}
            timestamp={message.timestamp}
            line={message.line}
            author={message.author}
          />
          <Markdown text={block.text} />
        </div>
      ) : (
        <div className="max-w-[85%] rounded-card border border-stroke bg-surface px-4 py-3 text-sm text-ink">
          <RoleLabel who={authorLabel(message)} timestamp={message.timestamp} line={message.line} />
          <BotMarkdown text={block.text} />
        </div>
      )
    }
    case 'attachment': {
      // The message's files together, where its first file was.
      const group = attachmentGroups(blocks).get(blocks.indexOf(block))
      return group ? (
        <div className="max-w-[85%]">
          <MediaGallery items={group} />
        </div>
      ) : null
    }
    case 'thinking':
      return (
        <details className="max-w-[85%] text-xs text-zinc-500">
          <summary className="cursor-pointer">Thinking</summary>
          <div className="whitespace-pre-wrap">{block.text}</div>
        </details>
      )
    case 'context':
      return <ContextToggle text={block.text} />
    case 'tool_use': {
      if (env.calm && pending.has(block.id) && (block.name === REPLY_TOOL || block.name === INTERIM_TOOL)) {
        return <ToolCall use={block} result={results.get(block.id)} pending />
      }
      if (block.name === REPLY_TOOL || block.name === INTERIM_TOOL) {
        // A rejected reply was retried; the accepted one follows.
        if (results.get(block.id)?.is_error) return null
        if (isRevisionUse(block)) {
          const input = block.input as Interim & { update_reply_id?: string }
          const target = input.update_reply_id || input.reply_id || ''
          // Shown in the reply it revised; an update still running changes nothing yet.
          if (loadedReplies.has(target) || !results.has(block.id)) return null
          // The revised reply is in older, unloaded history: show this version on its own until it loads.
          return <ReplyBubble reply={input} message={message} note="Update to an earlier reply" />
        }
        return (
          <ReplyBubble
            reply={block.input as Reply}
            message={message}
            revisions={revisions.get(block.id)}
            replyId={block.id}
          />
        )
      }
      if (hidden.has(block.id) && !rows.has(block.id)) return null
      if (folds.inWorkerRun.has(block.id)) return null
      const run = folds.workerRuns.get(block.id)
      if (run)
        return (
          <div className="w-full max-w-[85%]">
            <WorkerRun uses={run} results={results} pending={pending} />
          </div>
        )
      return (
        <>
          {rows.has(block.id) && (
            <div className="w-full max-w-[85%]">
              <FoldToggle row={rows.get(block.id)!} />
            </div>
          )}
          {!hidden.has(block.id) && (
            <div className="w-full max-w-[85%]">
              <ToolCall use={block} result={results.get(block.id)} pending={pending.has(block.id)} />
            </div>
          )}
        </>
      )
    }
    default:
      return null
  }
}

// Images a tool returned (renders, screenshots), shown under its card rather than inside it.
function ToolImages({ result }: { result?: ToolResult }) {
  const refs = imageRefs(result?.content)
  if (!refs.length) return null
  return (
    <div className="mt-1">
      <MediaGallery items={refs.map(ref => ({ id: ref.attachment_id, label: ref.name || 'image', image: true }))} />
    </div>
  )
}

// fromThread imported from ../calmTranscript.

function CallHeader({ call }: { call: Call }) {
  const [detail, setDetail] = useState<unknown>(null)
  const tokens = call.input_tokens + call.output_tokens
  const tone =
    call.status === 'completed'
      ? 'text-emerald-600'
      : call.status === 'awaiting_approval'
        ? 'text-amber-600'
        : call.status === 'stopped'
          ? 'text-zinc-600 dark:text-zinc-400'
          : 'text-red-600'
  return (
    <div className="my-2 text-xs text-zinc-500">
      <button
        className="flex w-full items-center gap-2 hover:text-zinc-800 dark:hover:text-zinc-100"
        onClick={async () => setDetail(detail ? null : await api.call(call.id))}
      >
        <span className="h-px flex-1 bg-zinc-200 dark:bg-zinc-800" />
        <span className="font-mono">{call.kind}</span>
        <span className={tone}>{call.status.replace('_', ' ')}</span>
        <span>{tokens.toLocaleString()} tokens</span>
        {call.model_name && <span>{call.model_name.replace(/\[1m\]$/, '')}</span>}
        <span className="h-px flex-1 bg-zinc-200 dark:bg-zinc-800" />
      </button>
      {call.error && (
        <div
          title={call.error_summary ? call.error : undefined}
          className={`mt-1 text-center ${call.status === 'stopped' ? 'text-zinc-500' : 'text-red-600'}`}
        >
          {call.status === 'stopped' ? `⏹ ${call.error}` : call.error_summary || call.error}
        </div>
      )}
      {detail != null && !!call.tools?.length && (
        <div className="mt-2 flex flex-wrap items-center gap-1">
          <span className="mr-1">Tools available:</span>
          {call.tools.map(name => (
            <span key={name} className="rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[11px] dark:bg-zinc-800">
              {name}
            </span>
          ))}
        </div>
      )}
      {detail != null && (
        <pre className="mt-2 max-h-96 overflow-auto rounded-lg bg-zinc-50 p-3 font-mono text-[11px] dark:bg-zinc-900">
          {pretty(detail)}
        </pre>
      )}
    </div>
  )
}

/** Tool call ids aren't unique across turns: pre-seeded calls are `preseed_0`, `preseed_1`… in
 *  every turn. Give repeated ids a per-message suffix (and point their results at it), so folds,
 *  results and durations of one turn don't leak into another. */
function uniqueToolIds(messages: Message[]): Message[] {
  const seen = new Map<string, number>()
  for (const message of messages)
    for (const block of message.blocks) if (block.type === 'tool_use') seen.set(block.id, (seen.get(block.id) ?? 0) + 1)
  if (![...seen.values()].some(n => n > 1)) return messages
  const current = new Map<string, string>()
  return messages.map(message => ({
    ...message,
    blocks: message.blocks.map(block => {
      if (block.type === 'tool_use' && seen.get(block.id)! > 1) {
        const id = `${block.id}@${message.line}`
        current.set(block.id, id)
        return { ...block, id }
      }
      if (block.type === 'tool_result' && current.has(block.tool_use_id))
        return { ...block, tool_use_id: current.get(block.tool_use_id)! }
      return block
    }),
  }))
}

const EMPTY_FOLDS: Folds = {
  hidden: new Set(),
  folded: new Set(),
  rows: new Map(),
  durations: new Map(),
  toggle: () => {},
  workerRuns: new Map(),
  inWorkerRun: new Set(),
}

function blockPartKey(block: Block, index: number): string {
  if (block.type === 'tool_use') return `tool:${block.id}`
  if (block.type === 'attachment') return `att:${block.id ?? index}`
  return `${block.type}:${index}`
}

function useLiveClock(active: boolean): number | undefined {
  const [now, setNow] = useState<number | undefined>(() => (active ? Date.now() : undefined))
  useEffect(() => {
    if (!active) return
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [active])
  return now
}

function WorkDisclosure({
  run,
  open,
  onToggle,
  now: givenNow,
  children,
}: {
  run: WorkRun
  open: boolean
  onToggle: () => void
  now?: number
  children: ReactNode
}) {
  const panelId = useId()
  const liveNow = useLiveClock(run.isLive && run.startedAt != null && givenNow === undefined)
  const now = givenNow ?? liveNow
  const { text } = workRunLabel(run, now)
  return (
    <div
      className="mt-3"
      data-testid="work-disclosure"
      data-work-state={run.isLive ? 'running' : 'done'}
      data-work-steps={run.stepCount}
    >
      <button
        type="button"
        data-testid="work-disclosure-toggle"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={onToggle}
        className="inline-flex max-w-full items-center gap-1.5 rounded-full px-2 py-0.5 text-left text-xs text-muted transition-colors hover:bg-raised hover:text-ink"
      >
        {run.isLive && (
          <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent motion-safe:animate-pulse" />
        )}
        <span className="truncate font-medium">{text}</span>
        <span aria-hidden="true" className={`shrink-0 transition-transform ${open ? 'rotate-90' : ''}`}>
          ›
        </span>
      </button>
      {open && (
        <div
          id={panelId}
          data-testid="work-timeline"
          className="mt-1.5 flex flex-col gap-1.5 border-l-2 border-stroke pl-3"
        >
          {children}
        </div>
      )}
    </div>
  )
}

function WorkTimeline({
  run,
  env,
  folds,
  highlight,
}: {
  run: WorkRun
  env: PartEnv
  folds: Folds
  highlight: number | null
}) {
  const { results, pending } = env
  type TimelineItem =
    | { kind: 'call_header'; key: string; call: Call }
    | { kind: 'worker_run'; key: string; line: number; uses: ToolUse[]; lines: number[] }
    | { kind: 'message_entry'; key: string; line: number; entries: WorkEntry[] }

  const items: TimelineItem[] = []
  let workerBatch: { line: number; uses: ToolUse[]; lines: number[] } | null = null
  const flushWorkerBatch = () => {
    if (!workerBatch) return
    items.push({
      kind: 'worker_run',
      key: `worker-${workerBatch.uses[0].id}`,
      line: workerBatch.line,
      uses: workerBatch.uses,
      lines: workerBatch.lines,
    })
    workerBatch = null
  }

  const pushMessageEntry = (line: number, entry: WorkEntry) => {
    const last = items[items.length - 1]
    if (last && last.kind === 'message_entry' && last.line === line) {
      last.entries.push(entry)
    } else {
      items.push({ kind: 'message_entry', key: `msg-${line}-${items.length}`, line, entries: [entry] })
    }
  }

  for (const entry of run.entries) {
    if (entry.kind === 'call_header') {
      flushWorkerBatch()
      items.push({ kind: 'call_header', key: `call-${entry.call.id}`, call: entry.call })
      continue
    }
    if (entry.kind === 'block' && entry.block.type === 'tool_use' && WORKER_TOOLS.has(entry.block.name)) {
      if (!workerBatch) {
        workerBatch = { line: entry.message.line, uses: [entry.block], lines: [entry.message.line] }
      } else {
        workerBatch.uses.push(entry.block)
        if (!workerBatch.lines.includes(entry.message.line)) workerBatch.lines.push(entry.message.line)
      }
      continue
    }
    if (entry.kind === 'block' && (entry.block.type === 'thinking' || entry.block.type === 'context') && workerBatch) {
      pushMessageEntry(entry.message.line, entry)
      continue
    }
    flushWorkerBatch()
    pushMessageEntry(entry.message.line, entry)
  }
  flushWorkerBatch()

  const anchoredLines = new Set<number>()
  const claimAnchor = (line: number): string | undefined => {
    if (anchoredLines.has(line)) return undefined
    anchoredLines.add(line)
    return messageAnchor(line)
  }

  return (
    <>
      {items.map(item => {
        if (item.kind === 'call_header') return <CallHeader key={item.key} call={item.call} />
        if (item.kind === 'worker_run') {
          const targeted = highlight != null && item.lines.includes(highlight)
          return (
            <div
              key={item.key}
              id={claimAnchor(item.line)}
              className={`w-full max-w-[85%] ${targeted ? 'message-target' : ''}`}
            >
              <WorkerRun uses={item.uses} results={results} pending={pending} />
            </div>
          )
        }
        const targeted = highlight === item.line
        return (
          <div
            key={item.key}
            id={claimAnchor(item.line)}
            className={`flex flex-col items-start gap-1 ${targeted ? 'message-target' : ''}`}
          >
            {item.entries.map((entry, idx) => {
              if (entry.kind === 'event') return <EventMessage key={`evt-${idx}`} message={entry.message} />
              if (entry.kind === 'resume')
                return (
                  <div
                    key={`res-${idx}`}
                    className="self-center text-xs text-zinc-500"
                    title={entry.message.blocks[0]?.type === 'text' ? entry.message.blocks[0].text : undefined}
                  >
                    ↻ Resumed after: {entry.reason}
                  </div>
                )
              if (entry.kind === 'context_panel') return <ContextPanel key={`ctx-${entry.call.id}`} call={entry.call} />
              if (entry.kind === 'block') {
                return (
                  <Fragment key={blockPartKey(entry.block, entry.blockIndex)}>
                    {renderBlock(entry.message, entry.block, entry.message.blocks, env, folds)}
                  </Fragment>
                )
              }
              return null
            })}
          </div>
        )
      })}
      {highlight != null && run.lines.has(highlight) && !anchoredLines.has(highlight) && (
        <div id={messageAnchor(highlight)} className="message-target" />
      )}
    </>
  )
}

const EMPTY_ARRAY: never[] = []

function findEchoMessage(messages: Message[], replyMessage: Message, replies: string[]): Message | undefined {
  const replyTexts = replyMessage.blocks
    .filter(isReplyUse)
    .map(b => String((b.input as Reply).text ?? ''))
    .filter(Boolean)
  if (!replyTexts.length) return undefined
  return messages.find(
    m =>
      m.line > replyMessage.line &&
      m.role === 'assistant' &&
      m.blocks.some(b => b.type === 'text' && echoesReply(b.text, replyTexts)),
  )
}

function isFinalAssistantReplyMessage(msg: Message, partIndices: number[], replies: string[]): boolean {
  if (msg.role !== 'assistant') return false
  return partIndices.some(bi => {
    const b = msg.blocks[bi]
    if (!b) return false
    if (isReplyUse(b)) return true
    return b.type === 'text' && !echoesReply(b.text, replies)
  })
}

function MessageTagFooter({
  tags,
  catalog,
  targetLine,
  alignRight,
  onAdd,
  onRemove,
}: {
  tags: string[]
  catalog: MessageTagDef[]
  targetLine: number
  alignRight: boolean
  onAdd?: (line: number, slug: string) => Promise<void> | void
  onRemove?: (line: number, slug: string) => Promise<void> | void
}) {
  const [pickerOpen, setPickerOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const bySlug = useMemo(() => new Map(catalog.map(item => [item.slug, item])), [catalog])
  const remaining = useMemo(() => catalog.filter(item => !tags.includes(item.slug)), [catalog, tags])
  if (!tags.length && (!onAdd || !remaining.length)) return null

  return (
    <div
      data-message-tags={targetLine}
      className={`mt-1 flex flex-wrap items-center gap-1 ${alignRight ? 'justify-end' : 'justify-start'}`}
    >
      {tags.map(slug => {
        const meta = bySlug.get(slug)
        return (
          <span
            key={slug}
            title={meta?.description || slug}
            className="inline-flex items-center gap-1 rounded-full border border-stroke/60 bg-surface/60 px-2 py-0.5 text-[11px] leading-4 text-muted"
          >
            {meta?.icon && <span aria-hidden="true">{meta.icon}</span>}
            <span>{meta?.label || slug}</span>
            {onRemove && (
              <button
                type="button"
                disabled={busy}
                aria-label={`Remove tag ${meta?.label || slug}`}
                onClick={async () => {
                  setBusy(true)
                  try {
                    await onRemove(targetLine, slug)
                  } finally {
                    setBusy(false)
                  }
                }}
                className="ml-0.5 rounded-full px-0.5 text-muted opacity-0 transition-opacity hover:text-danger focus-visible:opacity-100 group-hover/msg:opacity-100 disabled:opacity-40"
              >
                ×
              </button>
            )}
          </span>
        )
      })}
      {onAdd && remaining.length > 0 && (
        <span className="relative inline-flex items-center">
          <button
            type="button"
            disabled={busy}
            aria-label="Add tag to message"
            aria-expanded={pickerOpen}
            onClick={() => setPickerOpen(open => !open)}
            className="inline-flex h-5 items-center rounded-full border border-dashed border-stroke/70 px-1.5 text-[11px] leading-none text-muted opacity-0 transition-opacity hover:border-accent hover:text-ink focus-visible:opacity-100 group-hover/msg:opacity-100"
          >
            +
          </button>
          {pickerOpen && (
            <div
              role="menu"
              aria-label="Select message tag"
              className={`absolute bottom-full z-20 mb-1 flex min-w-40 flex-col rounded-card border border-stroke bg-surface p-1 shadow-lg ${
                alignRight ? 'right-0' : 'left-0'
              }`}
            >
              {remaining.map(item => (
                <button
                  key={item.slug}
                  type="button"
                  role="menuitem"
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true)
                    try {
                      await onAdd(targetLine, item.slug)
                      setPickerOpen(false)
                    } finally {
                      setBusy(false)
                    }
                  }}
                  className="flex items-center gap-1.5 rounded-control px-2 py-1 text-left text-xs text-ink hover:bg-raised disabled:opacity-50"
                >
                  {item.icon && <span aria-hidden="true">{item.icon}</span>}
                  <span className="truncate">{item.label}</span>
                </button>
              ))}
            </div>
          )}
        </span>
      )}
    </div>
  )
}

export function Transcript({
  messages: rawMessages,
  calls,
  files = EMPTY_ARRAY,
  complete = true,
  sent = EMPTY_ARRAY,
  workers = EMPTY_ARRAY,
  compactions = EMPTY_ARRAY,
  sessionId = '',
  highlight = null,
  voiceSessions = EMPTY_ARRAY,
  calm = true,
  now,
  messageTags = EMPTY_ARRAY,
  onAddMessageTag,
  onRemoveMessageTag,
}: {
  messages: Message[]
  calls: Call[]
  compactions?: Compaction[]
  sessionId?: string
  files?: AttachmentFile[]
  complete?: boolean // every message is loaded (no older page)
  sent?: SentCard[] // requests this chat sent (thread cards)
  workers?: Worker[]
  voiceSessions?: RealtimeVoiceSession[]
  highlight?: number | null // the line a link points at (#m-<line>)
  calm?: boolean // default true: collapse internal turn work into a single quiet disclosure row
  now?: number
  messageTags?: MessageTagDef[]
  onAddMessageTag?: (line: number, slug: string) => Promise<void> | void
  onRemoveMessageTag?: (line: number, slug: string) => Promise<void> | void
}) {
  const { sessions } = useContext(DirectoryContext)
  const location = useLocation()
  const effectiveHighlight = highlight ?? linkedLine(location.hash)
  const messages = useMemo(() => uniqueToolIds(rawMessages), [rawMessages])
  const chatMessages = useMemo(() => toChatMessages(messages), [messages])
  const contexts = useMemo(() => contextPlacement(messages, calls), [messages, calls])
  const [openFolds, setOpenFolds] = useState<Set<string>>(new Set())
  const [workOverrides, setWorkOverrides] = useState<Record<string, { open: boolean; highlight: number | null }>>({})
  const results = new Map<string, ToolResult>()
  for (const message of messages)
    for (const block of message.blocks) if (block.type === 'tool_result') results.set(block.tool_use_id, block)
  const pending = new Set(
    calls.flatMap(c => (c.status === 'awaiting_approval' ? c.pending_approvals.map(a => a.id) : [])),
  )
  const replies = messages.flatMap(m =>
    m.blocks.flatMap(b =>
      b.type === 'tool_use' && b.name === REPLY_TOOL ? [String((b.input as Reply).text ?? '')] : [],
    ),
  )
  const starts = new Map<number, Call>()
  for (const call of calls) if (call.first_sequence != null) starts.set(call.first_sequence, call)
  const made = placeFiles(messages, files, complete)
  // Place each session once at its creation time, respecting the loaded transcript window.
  const voiceBefore = new Map<number, RealtimeVoiceSession[]>()
  const voiceAfter: RealtimeVoiceSession[] = []
  const firstTime = messages.find(message => message.timestamp)?.timestamp
  for (const voice of [...voiceSessions].sort((a, b) => (a.created_at ?? '').localeCompare(b.created_at ?? ''))) {
    const created = voice.created_at ? Date.parse(voice.created_at) : NaN
    if (!complete && firstTime && created < Date.parse(firstTime)) continue
    const next = messages.find(message => message.timestamp && Date.parse(message.timestamp) > created)
    if (next) voiceBefore.set(next.line, [...(voiceBefore.get(next.line) ?? []), voice])
    else voiceAfter.push(voice)
  }
  const delegated: Delegated = {
    cards: new Map(sent.map(c => [c.message_id, c])),
    workers: new Map(workers.map(w => [w.id, w])),
    known: new Map([
      ...sessions.map(s => [s.id, s.title] as const),
      ...sent.map(c => [c.thread.id, c.thread.title] as const),
    ]),
  }
  const sentFrom = sentNotes(messages, calls, results, delegated.cards)
  const durations = toolDurations(messages)
  const folds: Folds = {
    ...(calm
      ? { hidden: new Set(), folded: new Set(), rows: new Map(), workerRuns: new Map(), inWorkerRun: new Set() }
      : {
          ...foldRuns(messages, results, pending, starts, replies, openFolds),
          ...workerStartRuns(messages, starts),
        }),
    durations,
    toggle: key =>
      setOpenFolds(open => {
        const next = new Set(open)
        if (next.has(key)) next.delete(key)
        else next.add(key)
        return next
      }),
  }
  const revisions = replyRevisions(messages, results)
  const loadedReplies = new Set(messages.flatMap(m => m.blocks.filter(isReplyUse).map(b => b.id)))
  const env: PartEnv = { calm, results, pending, replies, revisions, loadedReplies }

  const calmLayout = useMemo(
    () =>
      calm
        ? buildCalmLayout({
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
            known: delegated.known,
            cards: delegated.cards,
          })
        : null,
    [calm, messages, calls, compactions, files, complete, sent, workers, voiceSessions, sessions],
  )

  const isWorkOpen = (run: WorkRun): boolean => {
    const override = workOverrides[run.id]
    const highlighted = effectiveHighlight != null && run.lines.has(effectiveHighlight)
    if (override && !(highlighted && !override.open && override.highlight !== effectiveHighlight)) return override.open
    return highlighted
  }

  const toggleWork = (run: WorkRun) => {
    const currentlyOpen = isWorkOpen(run)
    setWorkOverrides(prev => ({ ...prev, [run.id]: { open: !currentlyOpen, highlight: effectiveHighlight } }))
  }

  // Parts: every Ergonaut block is drawn by its own card (renderBlock); the package supplies the list, keys and slots.
  const renderPart: RenderPart = (_part, { message, index }) => {
    if (calm) return null
    const meta = adapterMeta(message)
    return renderBlock(meta.source, meta.blocks[index], meta.blocks, env, folds)
  }
  // Messages: the shell around a message's parts (event and attributed messages, ids for links, call headers,
  // sent-to notes, files a bot made, context panels, compaction dividers, voice sessions).
  const renderMessage: RenderMessage = (chat, { parts }) => {
    const message = adapterMeta(chat).source
    if (calm && calmLayout) {
      const slots = calmLayout.get(message.line)
      if (!slots || !slots.length) return null
      return (
        <Fragment>
          {slots.map((slot, slotIdx) => {
            if (slot.kind === 'voice') {
              return slot.voices.map(voice => <VoiceSessionCard key={voice.id} session={voice} />)
            }
            if (slot.kind === 'work') {
              const open = isWorkOpen(slot.run)
              return (
                <Fragment key={slot.run.id}>
                  <WorkDisclosure run={slot.run} open={open} onToggle={() => toggleWork(slot.run)} now={now}>
                    <HoistedToolImagesContext.Provider value>
                      <WorkTimeline
                        run={slot.run}
                        env={env}
                        folds={{ ...EMPTY_FOLDS, durations }}
                        highlight={effectiveHighlight}
                      />
                    </HoistedToolImagesContext.Provider>
                  </WorkDisclosure>
                  {slot.run.toolUses.map(use => (
                    <ToolImages key={use.id} result={results.get(use.id)} />
                  ))}
                </Fragment>
              )
            }
            if (slot.kind === 'bot_files') {
              return (
                <div key={slot.key} className="mt-2">
                  <BotFiles files={slot.files} />
                </div>
              )
            }
            if (slot.kind === 'compaction') {
              return <CompactionDivider key={slot.key} compaction={slot.compaction} sessionId={sessionId} />
            }
            const msg = slot.message
            const body =
              slot.renderMode === 'event' ? (
                <EventMessage message={msg} />
              ) : slot.renderMode === 'attributed' ? (
                <AttributedMessage message={msg} />
              ) : slot.partIndices.length ? (
                <div className={`flex flex-col gap-1 ${msg.role === 'user' ? 'items-end' : 'items-start'}`}>
                  {slot.partIndices.map(bi => (
                    <Fragment key={blockPartKey(msg.blocks[bi], bi)}>
                      {renderBlock(msg, msg.blocks[bi], msg.blocks, env, { ...EMPTY_FOLDS, durations })}
                    </Fragment>
                  ))}
                </div>
              ) : null
            const isHuman = slot.turnIndex != null && isHumanTurnMessage(msg)
            const isFinalAssistant =
              slot.renderMode === 'parts' && isFinalAssistantReplyMessage(msg, slot.partIndices, replies)
            const isConversational = isHuman || isFinalAssistant
            const echoMsg =
              isFinalAssistant && slot.partIndices.some(bi => isReplyUse(msg.blocks[bi]))
                ? findEchoMessage(messages, msg, replies)
                : undefined
            const combinedTags = isConversational
              ? Array.from(new Set([...(msg.tags ?? []), ...(echoMsg?.tags ?? [])]))
              : []
            const tagTargetLine = echoMsg?.line ?? msg.line
            const handleRemoveTag =
              isConversational && onRemoveMessageTag
                ? async (_line: number, slug: string) => {
                    const sourceLine = echoMsg?.tags?.includes(slug)
                      ? echoMsg.line
                      : msg.tags?.includes(slug)
                        ? msg.line
                        : tagTargetLine
                    await onRemoveMessageTag(sourceLine, slug)
                  }
                : undefined
            return (
              <div
                key={slot.key}
                id={slot.showAnchor ? messageAnchor(msg.line) : undefined}
                data-turn-index={isHuman ? slot.turnIndex! : undefined}
                data-message-role={msg.role}
                className={`group/msg empty:hidden ${slotIdx > 0 ? 'mt-2' : toolsOnly(msg) ? 'mt-2' : 'mt-6'} ${slot.showAnchor && effectiveHighlight === msg.line ? 'message-target' : ''}`}
              >
                {body}
                {isConversational && (
                  <MessageTagFooter
                    tags={combinedTags}
                    catalog={messageTags}
                    targetLine={tagTargetLine}
                    alignRight={msg.role === 'user'}
                    onAdd={onAddMessageTag}
                    onRemove={handleRemoveTag}
                  />
                )}
                {slot.showSentFrom && sentFrom.has(msg.line) && (
                  <div className="mt-1 flex flex-wrap items-center justify-end gap-1.5 text-xs text-muted">
                    ↪ Sent to
                    {sentFrom.get(msg.line)!.map(card => (
                      <ThreadLink key={card.message_id} id={card.thread.id}>
                        {card.thread.title}
                      </ThreadLink>
                    ))}
                  </div>
                )}
                {slot.showContext && contexts.has(msg.line) && <ContextPanel call={contexts.get(msg.line)!} />}
                {(slot.compactions ?? []).map(c => (
                  <CompactionDivider key={c.id} compaction={c} sessionId={sessionId} />
                ))}
              </div>
            )
          })}
        </Fragment>
      )
    }

    const body =
      message.author?.kind === 'system' || message.provenance?.kind === 'event' ? (
        <EventMessage message={message} />
      ) : message.provenance?.kind && message.provenance.origin ? (
        <AttributedMessage message={message} />
      ) : parts.length ? (
        <div className={`flex flex-col gap-1 ${message.role === 'user' ? 'items-end' : 'items-start'}`}>{parts}</div>
      ) : null
    return (
      <Fragment>
        {(voiceBefore.get(message.line) ?? []).map(voice => (
          <VoiceSessionCard key={voice.id} session={voice} />
        ))}
        <div
          id={messageAnchor(message.line)}
          data-message-role={message.role}
          className={`group/msg empty:hidden ${toolsOnly(message) && !starts.has(message.line) ? 'mt-1.5' : 'mt-6'} ${effectiveHighlight === message.line ? 'message-target' : ''}`}
        >
          {starts.has(message.line) && <CallHeader call={starts.get(message.line)!} />}
          {body}
          {(isHumanTurnMessage(message) ||
            isFinalAssistantReplyMessage(
              message,
              message.blocks.map((_, i) => i),
              replies,
            )) && (
            <MessageTagFooter
              tags={message.tags ?? []}
              catalog={messageTags}
              targetLine={message.line}
              alignRight={message.role === 'user'}
              onAdd={onAddMessageTag}
              onRemove={onRemoveMessageTag}
            />
          )}
          {sentFrom.has(message.line) && (
            <div className="mt-1 flex flex-wrap items-center justify-end gap-1.5 text-xs text-muted">
              ↪ Sent to
              {sentFrom.get(message.line)!.map(card => (
                <ThreadLink key={card.message_id} id={card.thread.id}>
                  {card.thread.title}
                </ThreadLink>
              ))}
            </div>
          )}
          {made.has(message.line) && <BotFiles files={made.get(message.line)!} />}
          {contexts.has(message.line) && <ContextPanel call={contexts.get(message.line)!} />}
          {compactions
            .filter(c => c.upto_sequence === message.line)
            .map(c => (
              <CompactionDivider key={c.id} compaction={c} sessionId={sessionId} />
            ))}
        </div>
      </Fragment>
    )
  }
  return (
    <SessionContext.Provider value={sessionId}>
      <FilesContext.Provider value={files}>
        <DelegatedContext.Provider value={delegated}>
          <FoldContext.Provider value={folds}>
            <ChatTranscript
              messages={chatMessages}
              scroll="host"
              className="flex flex-col"
              renderPart={renderPart}
              renderMessage={renderMessage}
              header={made.has(-1) ? <BotFiles files={made.get(-1)!} /> : undefined}
              footer={voiceAfter.map(voice => (
                <VoiceSessionCard key={voice.id} session={voice} />
              ))}
            />
          </FoldContext.Provider>
        </DelegatedContext.Provider>
      </FilesContext.Provider>
    </SessionContext.Provider>
  )
}

/** A message that only carries tool calls and results: it sits close to the calls around it. */
function toolsOnly(message: Message): boolean {
  return message.blocks.every(
    b =>
      b.type === 'tool_result' ||
      b.type === 'thinking' ||
      b.type === 'context' ||
      (b.type === 'tool_use' && !isReplyUse(b)),
  )
}

/** The requests each turn sent on, keyed by the line of the user message that started it. */
function sentNotes(
  messages: Message[],
  calls: Call[],
  results: Map<string, ToolResult>,
  cards: Map<string, SentCard>,
): Map<number, SentCard[]> {
  const notes = new Map<number, SentCard[]>()
  for (const message of messages)
    for (const block of message.blocks) {
      if (block.type !== 'tool_use' || !SEND_TOOLS[block.name]) continue
      const card = cards.get(String(resultJson(results.get(block.id))?.message_id ?? ''))
      const call = calls.find(
        c =>
          c.first_sequence != null && c.first_sequence <= message.line && (c.last_sequence ?? Infinity) >= message.line,
      )
      const start = call && messages.find(m => m.line === call.first_sequence && m.role === 'user')
      if (!card || !start) continue
      notes.set(start.line, [...(notes.get(start.line) ?? []), card])
    }
  return notes
}
