import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { act, createElement } from 'react'
import type { Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import type { Message } from '../api'
import { extractTurns, TurnStepper } from './TurnStepper'

const msg = (line: number, role: string, blocks: Message['blocks'], timestamp: string | null = null): Message => ({
  line,
  role,
  blocks,
  timestamp,
})
const text = (line: number, role: string, value: string, timestamp: string | null = null) =>
  msg(line, role, [{ type: 'text', text: value }], timestamp)
const use = (line: number, id: string, name: string, input: unknown) =>
  msg(line, 'assistant', [{ type: 'tool_use', id, name, input }])
const result = (line: number, id: string, is_error = false) =>
  msg(line, 'user', [{ type: 'tool_result', tool_use_id: id, content: '', is_error }])

describe('extractTurns', () => {
  test('folds tools, ignores events, extracts accepted replies and pending turns', () => {
    const turns = extractTurns([
      text(1, 'user', '**Hello** [there](https://x.test)\nworld', '2025-01-01T12:00:00Z'),
      use(2, 'tool', 'search', {}),
      result(3, 'tool'),
      use(4, 'reply', 'send_reply', { text: 'First reply' }),
      result(5, 'reply'),
      use(6, 'bad', 'send_reply', { text: 'Rejected', update_reply_id: 'reply' }),
      result(7, 'bad', true),
      use(8, 'good', 'send_reply', { text: 'Updated reply', update_reply_id: 'reply' }),
      result(9, 'good'),
      { ...text(10, 'user', 'system'), author: { kind: 'system', ref: '', display_name: '' } },
      msg(11, 'user', [{ type: 'attachment', label: 'photo.png' }]),
      text(12, 'assistant', 'Final answer'),
      text(13, 'user', 'Still waiting'),
    ])
    expect(turns.map(t => [t.index, t.total, t.line, t.userSnippet, t.botSnippet])).toEqual([
      [1, 3, 1, 'Hello there world', 'Updated reply'],
      [2, 3, 11, 'photo.png', 'Final answer'],
      [3, 3, 13, 'Still waiting', null],
    ])
    expect(turns[0].timestamp).toBe(new Date('2025-01-01T12:00:00Z').toLocaleString())
    expect(turns[1].timestamp).toBeNull()
  })
  test('ignores unaccepted revisions and truncates long previews', () => {
    const turns = extractTurns([
      text(1, 'user', 'x'.repeat(150), 'invalid'),
      use(2, 'r', 'send_reply', { text: 'original' }),
      use(3, 'u', 'send_reply', { text: 'pending', update_reply_id: 'r' }),
    ])
    expect(turns[0].userSnippet.endsWith('…')).toBe(true)
    expect(turns[0].botSnippet).toBe('original')
    expect(turns[0].timestamp).toBeNull()
  })
})

let win: Window
let root: Root
let container: HTMLDivElement
let scroller: HTMLDivElement
let positions: Record<string, number>
const messages = [
  text(1, 'user', 'First', '2025-01-01T12:00:00Z'),
  text(2, 'assistant', 'Reply'),
  text(3, 'user', 'Second'),
]
beforeEach(async () => {
  win = new Window({ url: 'http://localhost' })
  Object.assign(globalThis, {
    window: win,
    document: win.document,
    navigator: win.navigator,
    HTMLElement: win.HTMLElement,
    Event: win.Event,
    MouseEvent: win.MouseEvent,
    requestAnimationFrame: (fn: FrameRequestCallback) => {
      fn(0)
      return 1
    },
    cancelAnimationFrame: () => {},
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  const { createRoot } = await import('react-dom/client')
  container = win.document.createElement('div')
  win.document.body.append(container)
  root = createRoot(container)
  scroller = win.document.createElement('div')
  positions = { 'm-1': 0, 'm-3': 200 }
  scroller.getBoundingClientRect = () => ({ top: 0 }) as DOMRect
  for (const id of Object.keys(positions)) {
    const el = win.document.createElement('div')
    el.id = id
    el.getBoundingClientRect = () => ({ top: positions[id] }) as DOMRect
    scroller.append(el)
  }
  win.document.body.append(scroller)
})
afterEach(() => {
  act(() => root.unmount())
  win.happyDOM.close()
})
function render(items = messages) {
  act(() => root.render(createElement(TurnStepper, { messages: items, transcriptRef: { current: scroller } })))
}

test('requires two turns and exposes responsive, active dots', () => {
  render(messages.slice(0, 1))
  expect(container.querySelector('nav')).toBeNull()
  render()
  expect(container.querySelector('[data-testid="turn-stepper"]')?.className).toContain('hidden')
  expect(container.querySelector('[data-testid="turn-stepper"]')?.className).toContain('md:flex')
  expect(container.querySelectorAll('button')).toHaveLength(2)
  expect(container.querySelector('button')?.getAttribute('aria-current')).toBe('step')
})
test('focus and hover display the preview and Escape dismisses it', () => {
  render()
  const button = container.querySelector('button')!
  act(() => button.focus())
  expect(container.textContent).toContain('1 of 2')
  expect(container.textContent).toContain('First')
  expect(container.textContent).toContain('Reply')
  expect(container.querySelector('time')?.textContent).toBe(new Date('2025-01-01T12:00:00Z').toLocaleString())
  act(() => button.dispatchEvent(new win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(container.querySelector('[role="tooltip"]')).toBeNull()
  act(() => button.dispatchEvent(new win.MouseEvent('mouseover', { bubbles: true })))
  expect(container.querySelector('[role="tooltip"]')).not.toBeNull()
  act(() => button.dispatchEvent(new win.MouseEvent('mouseout', { bubbles: true })))
  expect(container.querySelector('[role="tooltip"]')).toBeNull()
})
test('click scrolls only the transcript and scrolling tracks turns', () => {
  let options: ScrollToOptions | undefined
  scroller.scrollTo = ((value: ScrollToOptions) => {
    options = value
  }) as typeof scroller.scrollTo
  render()
  const buttons = container.querySelectorAll('button')
  act(() => buttons[1].click())
  expect(options).toEqual({ top: 176, behavior: 'smooth' })
  expect(buttons[1].getAttribute('aria-current')).toBe('step')
})
test('scroll tracking follows visible turn', () => {
  render()
  positions['m-1'] = -200
  positions['m-3'] = 10
  act(() => scroller.dispatchEvent(new win.Event('scroll')))
  expect(container.querySelectorAll('button')[1].getAttribute('aria-current')).toBe('step')
})
