import { afterEach, beforeEach, expect, test } from 'bun:test'
import { act } from 'react'
import type { Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import { api, type Call, type TurnContext } from '../api'
import { ContextPanel } from './ContextPanel'

let window: Window
let root: Root
let container: HTMLDivElement
const original = api.callContext

beforeEach(async () => {
  window = new Window({ url: 'http://localhost' })
  Object.assign(globalThis, {
    window,
    document: window.document,
    navigator: window.navigator,
    HTMLElement: window.HTMLElement,
    Event: window.Event,
    MouseEvent: window.MouseEvent,
    IS_REACT_ACT_ENVIRONMENT: true,
  })
  const { createRoot } = await import('react-dom/client')
  container = window.document.createElement('div')
  window.document.body.append(container)
  root = createRoot(container)
})

afterEach(() => {
  act(() => root.unmount())
  api.callContext = original
  window.happyDOM.close()
})

async function openContext(snapshot: unknown) {
  api.callContext = async () => snapshot as TurnContext
  act(() => root.render(<ContextPanel call={{ id: '1', context: {} } as Call} />))
  await act(async () => container.querySelector('button')!.click())
  return container.textContent || ''
}

test('renders malformed nested context values safely', async () => {
  const text = await openContext({
    native_messages: { count: {}, first_sequence: [] },
    compaction: { upto_sequence: {}, message_count: true, reason: {}, created_at: [], summary: {} },
    sections: [{ title: {}, tokens: {}, text: {} }],
  })
  expect(text).toContain('Compaction through #— · 0 messages')
  expect(text).toContain('0 tokens')
  expect(text).not.toContain('native messages')
})

test('renders valid context and guards malformed first sequence', async () => {
  const text = await openContext({
    prompt_tokens: 123,
    native_messages: { count: 2, first_sequence: {} },
    compaction: { upto_sequence: 4, message_count: 3, reason: 'limit', created_at: 'today', summary: 'Summary' },
    sections: [{ title: 'Skills', tokens: 10, text: 'Body' }],
  })
  expect(text).toContain('2 native messages (oldest #—)')
  expect(text).toContain('Compaction through #4 · 3 messages')
  expect(text).toContain('limit · today')
  expect(text).toContain('Skills · 10 tokens')
  expect(text).toContain('Summary')
})
