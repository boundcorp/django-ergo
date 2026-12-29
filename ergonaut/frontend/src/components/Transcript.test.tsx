import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { act, createElement, useLayoutEffect } from 'react'
import type { Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import { MemoryRouter } from 'react-router-dom'
import type { AttachmentFile, Call, Message, SentCard, Worker } from '../api'
import { formatWorkDuration } from '../calmTranscript'
import { MarkdownReaderOwner } from './MarkdownReaderOwner'
import { Transcript } from './Transcript'

let win: Window
let root: Root
let container: HTMLDivElement

beforeEach(async () => {
  win = new Window({ url: 'http://localhost' })
  Object.assign(globalThis, {
    window: win,
    document: win.document,
    navigator: win.navigator,
    HTMLElement: win.HTMLElement,
    Event: win.Event,
    MouseEvent: win.MouseEvent,
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  const { createRoot } = await import('react-dom/client')
  container = win.document.createElement('div')
  win.document.body.append(container)
  root = createRoot(container)
})

afterEach(() => {
  act(() => root.unmount())
  win.happyDOM.close()
})

const textMsg = (line: number, role: 'user' | 'assistant', text: string, timestamp: string | null = null): Message => ({
  line,
  role,
  timestamp,
  blocks: [{ type: 'text', text }],
})

const toolUseMsg = (
  line: number,
  uses: { id: string; name: string; input?: unknown }[],
  timestamp: string | null = null,
  extraBlocks: Message['blocks'] = [],
): Message => ({
  line,
  role: 'assistant',
  timestamp,
  blocks: [
    ...extraBlocks,
    ...uses.map(u => ({ type: 'tool_use' as const, id: u.id, name: u.name, input: u.input ?? {} })),
  ],
})

const toolResultMsg = (
  line: number,
  results: { id: string; content?: unknown; is_error?: boolean }[],
  timestamp: string | null = null,
): Message => ({
  line,
  role: 'user',
  timestamp,
  blocks: results.map(r => ({
    type: 'tool_result' as const,
    tool_use_id: r.id,
    content: r.content ?? 'ok',
    is_error: r.is_error,
  })),
})

const replyMsg = (
  line: number,
  id: string,
  text: string,
  timestamp: string | null = null,
  attachments?: string[],
): Message => ({
  line,
  role: 'assistant',
  timestamp,
  blocks: [
    { type: 'text', text },
    {
      type: 'tool_use',
      id,
      name: 'send_reply',
      input: { text, ...(attachments ? { attachments } : {}) },
    },
  ],
})

const makeCall = (over: Partial<Call> = {}): Call => ({
  id: 'call-1',
  kind: 'chat_reply',
  status: 'completed',
  request: '',
  response: null,
  error: '',
  first_sequence: 0,
  last_sequence: 999,
  model_name: 'claude-sonnet',
  input_tokens: 1000,
  output_tokens: 200,
  turns_used: 1,
  pending_approvals: [],
  tools: [],
  created_at: '2026-06-01T10:00:00Z',
  ...over,
})

function renderTranscript(
  props: Partial<Parameters<typeof Transcript>[0]> & { messages: Message[] },
  initialEntry = '/s/session-1',
) {
  act(() => {
    root.render(
      createElement(
        MemoryRouter,
        { initialEntries: [initialEntry] },
        createElement(
          MarkdownReaderOwner,
          null,
          createElement(Transcript, {
            calls: [],
            sessionId: 'session-1',
            ...props,
          }),
        ),
      ),
    )
  })
}

const disclosures = () =>
  Array.from(container.querySelectorAll<HTMLButtonElement>('[data-testid="work-disclosure-toggle"]'))

describe('Transcript calm mode', () => {
  test('defaults to calm mode: folds >3 tool calls, failed calls, thinking, wake events, worker starts, and SEND_TOOLS into one disclosure row', () => {
    const worker: Worker = {
      id: 'w-1',
      session_id: 'session-1',
      title: 'Fix tests',
      function: 'agent:orca',
      status: 'completed',
      progress: 'Done',
      result: null,
      error: '',
      created_at: '2026-06-01T10:00:05Z',
      completed_at: '2026-06-01T10:00:35Z',
    }
    const messages: Message[] = [
      textMsg(0, 'user', 'Please investigate the outage', '2026-06-01T10:00:00Z'),
      {
        line: 1,
        role: 'user',
        timestamp: '2026-06-01T10:00:02Z',
        author: { kind: 'system', ref: 'wake', display_name: 'Self-wake' },
        provenance: { kind: 'event' },
        blocks: [{ type: 'text', text: 'Scheduled wake fired' }],
      },
      toolUseMsg(
        2,
        [
          { id: 't1', name: 'read_file', input: { path: 'a.ts' } },
          { id: 't2', name: 'grep_search', input: { q: 'err' } },
          { id: 't3', name: 'ergo_bash_run', input: { command: 'false' } },
          { id: 't4', name: 'ergo_bash_run', input: { command: 'npm test' } },
          { id: 't5', name: 'orca_start_worker', input: {} },
          { id: 't6', name: 'ergo_thread_send', input: { bot: 'research', message: 'check logs' } },
        ],
        '2026-06-01T10:00:03Z',
        [{ type: 'thinking', text: 'Internal reasoning chain' }],
      ),
      toolResultMsg(
        3,
        [
          { id: 't1', content: 'ok' },
          { id: 't2', content: 'found' },
          { id: 't3', content: 'boom failed command', is_error: true },
          { id: 't4', content: 'all good' },
          { id: 't5', content: JSON.stringify({ id: 'w-1' }) },
          {
            id: 't6',
            content: JSON.stringify({ session_id: '12345678-1234-1234-1234-123456789abc', bot: 'research' }),
          },
        ],
        '2026-06-01T10:00:45Z',
      ),
      replyMsg(4, 'r1', 'Root cause found and resolved.', '2026-06-01T10:00:46Z'),
    ]

    renderTranscript({
      messages,
      calls: [makeCall({ first_sequence: 0, last_sequence: 4 })],
      workers: [worker],
    })

    // Human message and bot reply take primary visual space.
    expect(container.textContent).toContain('Please investigate the outage')
    expect(container.textContent).toContain('Root cause found and resolved.')
    // Semantic marker on human turn container.
    expect(container.querySelector('[data-turn-index="0"]')?.textContent).toContain('Please investigate the outage')
    expect(container.querySelectorAll('[data-turn-index]')).toHaveLength(1)

    // Internal plumbing is folded behind one quiet disclosure row.
    const toggles = disclosures()
    expect(toggles).toHaveLength(1)
    expect(toggles[0].getAttribute('aria-expanded')).toBe('false')
    expect(toggles[0].textContent).toContain('Coordinating with research · 43s')

    // None of the internal cards are in the DOM while collapsed.
    expect(container.textContent).not.toContain('read_file')
    expect(container.textContent).not.toContain('boom failed command')
    expect(container.textContent).not.toContain('Internal reasoning chain')
    expect(container.textContent).not.toContain('Scheduled wake fired')
    expect(container.textContent).not.toContain('Fix tests')
    expect(container.textContent).not.toContain('check logs')

    // Click to expand reveals the full timeline.
    act(() => toggles[0].click())
    expect(toggles[0].getAttribute('aria-expanded')).toBe('true')
    const timeline = container.querySelector('[data-testid="work-timeline"]')!
    expect(timeline.textContent).toContain('read_file')
    expect(timeline.textContent).toContain('ergo_bash_run')
    expect(timeline.textContent).toContain('error:')
    const failedCardBtn = Array.from(
      timeline.querySelectorAll<HTMLButtonElement>('button[title="ergo_bash_run"]'),
    ).find(b => b.textContent?.includes('command=false'))!
    act(() => failedCardBtn.click())
    expect(timeline.textContent).toContain('boom failed command')
    expect(timeline.textContent).toContain('Thinking')
    expect(timeline.textContent).toContain('Scheduled wake fired')
    expect(timeline.textContent).toContain('Fix tests')
    expect(timeline.textContent).toContain('check logs')

    // Click again collapses it back.
    act(() => toggles[0].click())
    expect(toggles[0].getAttribute('aria-expanded')).toBe('false')
    expect(container.querySelector('[data-testid="work-timeline"]')).toBeNull()
  })

  test('formats durations (<1s, seconds, minutes, hours) and falls back to step count when timestamps are missing', () => {
    expect(formatWorkDuration(250)).toBe('<1s')
    expect(formatWorkDuration(43_000)).toBe('43s')
    expect(formatWorkDuration(135_000)).toBe('2m 15s')
    expect(formatWorkDuration(3_900_000)).toBe('1h 5m')

    // <1s duration
    renderTranscript({
      messages: [
        toolUseMsg(0, [{ id: 'a', name: 'read_file' }], '2026-06-01T10:00:00.000Z'),
        toolResultMsg(1, [{ id: 'a' }], '2026-06-01T10:00:00.400Z'),
      ],
    })
    expect(disclosures()[0].textContent).toContain('Worked for <1s')

    // Missing timestamps -> step count
    renderTranscript({
      messages: [
        toolUseMsg(0, [
          { id: 'a', name: 'read_file' },
          { id: 'b', name: 'grep_search' },
          { id: 'c', name: 'edit_file' },
          { id: 'd', name: 'run_tests' },
        ]),
        toolResultMsg(1, [{ id: 'a' }, { id: 'b' }, { id: 'c' }, { id: 'd' }]),
      ],
    })
    expect(disclosures()[0].textContent).toContain('Worked · 4 steps')
  })

  test('selects Coordinating with <target> from bot, thread title, SentCard, or parent for ergo_message_up', () => {
    const targetId = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
    const sent: SentCard[] = [
      {
        message_id: 'm1',
        created_at: '',
        status: 'done',
        text: 'Please deploy',
        reply: '',
        prs: [],
        thread: {
          id: targetId,
          title: 'Deploy helper',
          bot: 'devbox',
          role: 'thread',
          archived: false,
          attention: false,
          state: 'idle',
          started_by: '',
          started_by_id: '',
          working_for: 0,
          waiting_on: 0,
          workers_running: 0,
        },
      },
    ]

    renderTranscript({
      messages: [
        toolUseMsg(0, [{ id: 's1', name: 'ergo_thread_send', input: { thread: 'new' } }], '2026-06-01T10:00:00Z'),
        toolResultMsg(
          1,
          [{ id: 's1', content: JSON.stringify({ message_id: 'm1', session_id: targetId }) }],
          '2026-06-01T10:00:43Z',
        ),
      ],
      sent,
    })
    expect(disclosures()[0].textContent).toContain('Coordinating with devbox · 43s')

    // ergo_message_up falls back to 'parent' when no bot name is attached
    renderTranscript({
      messages: [
        toolUseMsg(0, [{ id: 'u1', name: 'ergo_message_up', input: { message: 'Ready' } }], '2026-06-01T10:00:00Z'),
        toolResultMsg(1, [{ id: 'u1', content: JSON.stringify({ status: 'sent' }) }], '2026-06-01T10:00:08Z'),
      ],
    })
    expect(disclosures()[0].textContent).toContain('Coordinating with parent · 8s')
  })

  test('CRITICAL SAFETY: pending human approval ALWAYS stays expanded inline outside the fold, and folds once resolved', () => {
    const messages: Message[] = [
      textMsg(0, 'user', 'Run migration', '2026-06-01T10:00:00Z'),
      toolUseMsg(
        1,
        [
          { id: 't1', name: 'read_file', input: { path: 'schema.sql' } },
          { id: 't2', name: 'list_files', input: {} },
          { id: 'ap1', name: 'ergo_bash_run', input: { command: 'python manage.py migrate' } },
        ],
        '2026-06-01T10:00:05Z',
      ),
    ]

    // While awaiting approval, ap1 MUST remain visible inline outside the collapsed disclosure.
    renderTranscript({
      messages,
      calls: [
        makeCall({
          status: 'awaiting_approval',
          first_sequence: 0,
          last_sequence: null,
          pending_approvals: [{ id: 'ap1', name: 'ergo_bash_run', input: { command: 'python manage.py migrate' } }],
        }),
      ],
    })

    expect(disclosures()).toHaveLength(1)
    expect(disclosures()[0].getAttribute('aria-expanded')).toBe('false')
    expect(container.textContent).not.toContain('read_file')
    expect(container.textContent).toContain('ergo_bash_run')
    expect(container.textContent).toContain('needs approval')

    // Once resolved/completed, ap1 folds cleanly inside the turn's work disclosure.
    renderTranscript({
      messages: [
        ...messages,
        toolResultMsg(
          2,
          [
            { id: 't1', content: 'ok' },
            { id: 't2', content: 'ok' },
            { id: 'ap1', content: 'Applied 1 migration' },
          ],
          '2026-06-01T10:00:20Z',
        ),
        replyMsg(3, 'r1', 'Migration completed.', '2026-06-01T10:00:21Z'),
      ],
      calls: [makeCall({ status: 'completed', first_sequence: 0, last_sequence: 3 })],
    })

    expect(disclosures()).toHaveLength(1)
    expect(disclosures()[0].textContent).toContain('Worked for 15s')
    expect(container.textContent).not.toContain('ergo_bash_run')
    expect(container.textContent).not.toContain('needs approval')
    expect(container.textContent).toContain('Migration completed.')
  })

  test('file attachments and markdown artifacts stay visible outside collapsed internal-work disclosures', () => {
    const files: AttachmentFile[] = [
      {
        id: 'md-1',
        filename: 'audit-report.md',
        kind: 'document',
        media_type: 'text/markdown',
        size: 1024,
        created_at: '2026-06-01T10:00:10Z',
        source: 'bot',
      },
      {
        id: 'img-1',
        filename: 'diagram.png',
        kind: 'image',
        media_type: 'image/png',
        size: 2048,
        created_at: '2026-06-01T10:00:12Z',
        source: 'bot',
      },
    ]

    const messages: Message[] = [
      textMsg(0, 'user', 'Create report and diagram', '2026-06-01T10:00:00Z'),
      toolUseMsg(
        1,
        [
          { id: 't1', name: 'ergo_attachments_create', input: { filename: 'audit-report.md' } },
          { id: 't2', name: 'ergo_attachments_create', input: { filename: 'diagram.png' } },
        ],
        '2026-06-01T10:00:05Z',
      ),
      toolResultMsg(2, [{ id: 't1' }, { id: 't2' }], '2026-06-01T10:00:15Z'),
      {
        line: 3,
        role: 'assistant',
        timestamp: '2026-06-01T10:00:16Z',
        blocks: [{ type: 'attachment', id: 'img-1', label: 'diagram.png', kind: 'image', media_type: 'image/png' }],
      },
      replyMsg(4, 'r1', 'Here is your audit report.', '2026-06-01T10:00:17Z', ['audit-report.md']),
    ]

    renderTranscript({
      messages,
      files,
      calls: [makeCall({ first_sequence: 0, last_sequence: 4 })],
    })

    // Work disclosure is collapsed, yet both the markdown artifact card and image attachment remain visible.
    expect(disclosures()).toHaveLength(1)
    expect(disclosures()[0].getAttribute('aria-expanded')).toBe('false')
    expect(container.textContent).not.toContain('ergo_attachments_create')
    expect(container.textContent).toContain('audit-report.md')
    expect(container.textContent).toContain('Markdown document')
    expect(container.querySelector('img[alt="diagram.png"]')).not.toBeNull()

    // Even when a bot-created file is placed onto an internal tool message line (via placeFiles), it is hoisted outside the fold.
    const unattachedFiles: AttachmentFile[] = [
      {
        id: 'md-2',
        filename: 'unattached-notes.md',
        kind: 'document',
        media_type: 'text/markdown',
        size: 512,
        created_at: '2026-06-01T10:00:08Z',
        source: 'bot',
      },
    ]
    renderTranscript({
      messages: [
        textMsg(0, 'user', 'Generate notes', '2026-06-01T10:00:00Z'),
        toolUseMsg(1, [{ id: 't1', name: 'ergo_attachments_create' }], '2026-06-01T10:00:05Z'),
        toolResultMsg(2, [{ id: 't1' }], '2026-06-01T10:00:15Z'),
        replyMsg(3, 'r1', 'Done.', '2026-06-01T10:00:16Z'),
      ],
      files: unattachedFiles,
      calls: [makeCall({ first_sequence: 0, last_sequence: 3 })],
    })
    expect(disclosures()[0].getAttribute('aria-expanded')).toBe('false')
    expect(container.textContent).toContain('unattached-notes.md')
    expect(container.textContent).toContain('Markdown document')
  })

  test('deep links (#msg-... and #m-...) targeting a folded internal item auto-expand its disclosure', () => {
    const messages: Message[] = [
      textMsg(0, 'user', 'Investigate', '2026-06-01T10:00:00Z'),
      toolUseMsg(1, [{ id: 't1', name: 'read_file' }], '2026-06-01T10:00:01Z'),
      toolResultMsg(2, [{ id: 't1' }], '2026-06-01T10:00:02Z'),
      toolUseMsg(3, [{ id: 't2', name: 'grep_search' }], '2026-06-01T10:00:03Z'),
      toolResultMsg(4, [{ id: 't2' }], '2026-06-01T10:00:04Z'),
      replyMsg(5, 'r1', 'Found it.', '2026-06-01T10:00:05Z'),
    ]

    // Deep link via #msg-3 hash in router URL
    renderTranscript({ messages, calls: [makeCall({ first_sequence: 0, last_sequence: 5 })] }, '/s/session-1#msg-3')
    expect(disclosures()[0].getAttribute('aria-expanded')).toBe('true')
    const targeted = container.querySelector('#m-3')!
    expect(targeted).not.toBeNull()
    expect(targeted.className).toContain('message-target')
    expect(targeted.textContent).toContain('grep_search')

    // User can still collapse it manually after auto-expand.
    act(() => disclosures()[0].click())
    expect(disclosures()[0].getAttribute('aria-expanded')).toBe('false')

    // Highlight prop (#m-1) also auto-expands.
    renderTranscript({
      messages,
      calls: [makeCall({ first_sequence: 0, last_sequence: 5 })],
      highlight: 1,
    })
    expect(disclosures()[0].getAttribute('aria-expanded')).toBe('true')
    expect(container.querySelector('#m-1')?.className).toContain('message-target')
  })

  test('preserves files and compactions on pure result lines with and without an open run', () => {
    const file = (id: string, created_at: string): AttachmentFile => ({
      id,
      filename: `${id}.md`,
      kind: 'document',
      media_type: 'text/markdown',
      size: 12,
      created_at,
      source: 'bot',
    })
    const messages = [
      toolUseMsg(0, [{ id: 'a', name: 'read_file' }], '2026-06-01T10:00:00Z'),
      toolResultMsg(1, [{ id: 'a' }], '2026-06-01T10:00:01Z'),
      replyMsg(2, 'reply', 'Done', '2026-06-01T10:00:03Z'),
      toolResultMsg(3, [{ id: 'reply' }], '2026-06-01T10:00:04Z'),
      textMsg(4, 'user', 'Next', '2026-06-01T10:00:06Z'),
    ]
    renderTranscript({
      messages,
      files: [file('during', '2026-06-01T10:00:02Z'), file('after', '2026-06-01T10:00:05Z')],
      compactions: [1, 3].map(line => ({
        id: `c${line}`,
        upto_sequence: line,
        message_count: line,
        reason: '',
        created_at: '',
      })),
    })
    expect(disclosures()[0].getAttribute('aria-expanded')).toBe('false')
    for (const label of [
      'during.md',
      'after.md',
      'Earlier messages summarized (1 messages)',
      'Earlier messages summarized (3 messages)',
    ])
      expect(container.textContent?.split(label)).toHaveLength(2)
    act(() => disclosures()[0].click())
    expect(container.textContent?.split('during.md')).toHaveLength(2)
    expect(container.textContent?.split('Earlier messages summarized (1 messages)')).toHaveLength(2)
  })

  test('tool result images remain visible when work is collapsed without duplicates when expanded', () => {
    renderTranscript({
      messages: [
        toolUseMsg(0, [{ id: 'image-tool', name: 'render' }]),
        toolResultMsg(1, [
          { id: 'image-tool', content: [{ type: 'image_ref', attachment_id: 'pic', name: 'result.png' }] },
        ]),
      ],
    })
    expect(container.querySelectorAll('img[alt="result.png"]')).toHaveLength(1)
    act(() => disclosures()[0].click())
    expect(container.querySelectorAll('img[alt="result.png"]')).toHaveLength(1)
  })

  test('a new highlight restores a collapsed anchor before parent layout effects run', () => {
    const messages = [toolUseMsg(1, [{ id: 'a', name: 'read_file' }]), toolUseMsg(2, [{ id: 'b', name: 'read_file' }])]
    let found = false
    function Parent({ highlight }: { highlight: number }) {
      useLayoutEffect(() => {
        found = !!document.getElementById(`m-${highlight}`)
      }, [highlight])
      return createElement(Transcript, { messages, calls: [], highlight })
    }
    const render = (highlight: number) =>
      act(() =>
        root.render(
          createElement(
            MemoryRouter,
            null,
            createElement(MarkdownReaderOwner, null, createElement(Parent, { highlight })),
          ),
        ),
      )
    render(1)
    act(() => disclosures()[0].click())
    expect(container.querySelector('#m-2')).toBeNull()
    render(2)
    expect(found).toBe(true)
    act(() => disclosures()[0].click())
    expect(container.querySelector('#m-2')).toBeNull()
  })

  test('pending reply revisions remain visible as approval cards', () => {
    const messages = [
      toolUseMsg(1, [
        { id: 'pending-reply', name: 'send_reply', input: { update_reply_id: 'earlier', text: 'revision' } },
      ]),
    ]
    renderTranscript({
      messages,
      calls: [
        makeCall({
          status: 'awaiting_approval',
          pending_approvals: [{ id: 'pending-reply', name: 'send_reply', input: {} }],
        }),
      ],
    })
    expect(container.textContent).toContain('needs approval')
    expect(container.querySelector('button[title="send_reply"]')).not.toBeNull()
  })

  test('shows live streaming work disclosure and uses theme-aware dark/light semantic classes', () => {
    win.document.documentElement.classList.add('dark')
    const liveMessages: Message[] = [
      textMsg(0, 'user', 'Check cluster', '2026-06-01T10:00:00Z'),
      toolUseMsg(1, [{ id: 't1', name: 'read_file' }], '2026-06-01T10:00:02Z'),
      toolResultMsg(2, [{ id: 't1' }], '2026-06-01T10:00:14Z'),
      toolUseMsg(3, [{ id: 't2', name: 'ergo_bash_run' }], '2026-06-01T10:00:14Z'),
    ]
    const now = Date.parse('2026-06-01T10:00:17Z')

    renderTranscript({
      messages: liveMessages,
      calls: [makeCall({ status: 'in_progress', first_sequence: 0, last_sequence: null })],
      now,
    })

    const toggle = disclosures()[0]
    expect(container.querySelector('[data-testid="work-disclosure"]')?.getAttribute('data-work-state')).toBe('running')
    expect(toggle.textContent).toContain('Working · 15s')
    expect(toggle.className).toContain('text-muted')
    expect(toggle.className).toContain('hover:bg-raised')
    expect(toggle.className).toContain('hover:text-ink')
    expect(toggle.querySelector('[class*="animate-pulse"]')).not.toBeNull()

    // Live turn without timestamps falls back to "Working…".
    renderTranscript({
      messages: [textMsg(0, 'user', 'Go'), toolUseMsg(1, [{ id: 't1', name: 'read_file' }])],
      calls: [makeCall({ status: 'in_progress', first_sequence: 0, last_sequence: null })],
    })
    expect(disclosures()[0].textContent).toContain('Working…')
    expect(win.document.documentElement.classList.contains('dark')).toBe(true)
  })

  test('DOM sanity check: 20+ tool calls + SEND_TOOLS + failed call + pending approval + attachment collapses cleanly', () => {
    const t0 = Date.parse('2026-06-01T10:00:00Z')
    const uses = Array.from({ length: 22 }, (_, i) => ({
      id: `tool-${i}`,
      name: i === 5 ? 'ergo_thread_send' : `workspace_tool_${i}`,
      input: i === 5 ? { bot: 'devbox', message: 'sync PR' } : { step: i },
    }))
    const results = uses.map((u, i) => ({
      id: u.id,
      content:
        i === 5 ? JSON.stringify({ bot: 'devbox', session_id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb' }) : `res-${i}`,
      is_error: i === 9,
    }))

    const messages: Message[] = [
      textMsg(0, 'user', 'Audit and ship', new Date(t0).toISOString()),
      ...uses.flatMap((u, i) => [
        toolUseMsg(1 + i * 2, [u], new Date(t0 + (i + 1) * 1000).toISOString()),
        toolResultMsg(2 + i * 2, [results[i]], new Date(t0 + (i + 2) * 1000).toISOString()),
      ]),
      toolUseMsg(
        50,
        [{ id: 'pending-1', name: 'ergo_bash_run', input: { command: 'git push' } }],
        new Date(t0 + 25_000).toISOString(),
      ),
      {
        line: 51,
        role: 'assistant',
        timestamp: new Date(t0 + 26_000).toISOString(),
        blocks: [
          { type: 'attachment', id: 'rep-1', label: 'summary.md', kind: 'document', media_type: 'text/markdown' },
        ],
      },
      replyMsg(52, 'final-r', 'Ready to push once approved.', new Date(t0 + 27_000).toISOString()),
    ]
    const calls = [
      makeCall({
        status: 'awaiting_approval',
        first_sequence: 0,
        last_sequence: null,
        pending_approvals: [{ id: 'pending-1', name: 'ergo_bash_run', input: { command: 'git push' } }],
      }),
    ]

    // Before (verbose / non-calm mode)
    renderTranscript({ messages, calls, calm: false })
    const beforeToolButtons = container.querySelectorAll('button[title]').length
    const beforeSendCards = container.querySelectorAll('details').length
    const beforeVisibleCount = beforeToolButtons + beforeSendCards

    // After (default calm mode)
    renderTranscript({ messages, calls })
    const afterDisclosureCount = disclosures().length
    const afterVisibleToolButtons = container.querySelectorAll('button[title]').length
    const afterDisclosures = disclosures().map(d => d.textContent)

    expect(beforeVisibleCount).toBeGreaterThanOrEqual(7) // 3 un-folded calls + SEND_TOOLS + failed + pending + fold toggle
    expect(afterDisclosureCount).toBe(1)
    expect(afterDisclosures[0]).toContain('Coordinating with devbox · 22s')
    // Only the 1 pending approval tool button remains outside the collapsed disclosure
    expect(container.querySelectorAll('button[title="ergo_bash_run"]')).toHaveLength(1)
    expect(container.textContent).toContain('needs approval')
    expect(container.textContent).toContain('summary.md')
    expect(container.textContent).toContain('Ready to push once approved.')
    expect(afterVisibleToolButtons).toBe(1)
    expect(afterVisibleToolButtons).toBeLessThan(beforeToolButtons)
    console.info(
      `[DOM sanity check] before(calm=false): toolButtons=${beforeToolButtons}, sendDetails=${beforeSendCards}, total=${beforeVisibleCount} | after(calm=true): disclosures=${afterDisclosureCount}, inlineToolButtons=${afterVisibleToolButtons} (pending approval only)`,
    )
  })
})
