import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import { act, createElement } from 'react'
import type { createRoot as CreateRoot, Root } from 'react-dom/client'
import { Window } from 'happy-dom'
import { api, ApiError, type RecurringWake } from '../api'
import { RecurringWakeNotice } from './RecurringWakeNotice'

const schedule: RecurringWake = {
  id: 'schedule-1',
  note: 'Check the oven',
  status: 'active',
  interval_seconds: 300,
  next_run_at: '2026-11-13T15:05:00Z',
  expires_at: '2026-11-13T17:00:00Z',
  max_occurrences: 12,
  occurrences: 2,
  periodic_checkins: false,
  blocked_reason: '',
}
let window: Window
let root: Root
let createRoot: typeof CreateRoot
let container: HTMLDivElement
const originalControl = api.controlRecurringWake
const originalStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')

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
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: window.localStorage })
  // React DOM captures document during module initialization; install the test DOM before loading it.
  createRoot = (await import('react-dom/client')).createRoot
  container = window.document.createElement('div')
  window.document.body.append(container)
  root = createRoot(container)
})
afterEach(() => {
  act(() => root.unmount())
  api.controlRecurringWake = originalControl
  if (originalStorage) Object.defineProperty(globalThis, 'localStorage', originalStorage)
  else Reflect.deleteProperty(globalThis, 'localStorage')
  window.happyDOM.close()
})

function render(
  schedules: RecurringWake[] = [schedule],
  sessionId = 'thread-1',
  onChange: (s: RecurringWake) => void = () => {},
) {
  act(() => root.render(createElement(RecurringWakeNotice, { sessionId, schedules, onChange })))
}
function toggle(): HTMLButtonElement {
  const found = container.querySelector<HTMLButtonElement>('[data-testid="recurring-wake-toggle"]')
  if (!found) throw new Error('Missing recurring wake toggle button')
  return found
}
function expand() {
  if (toggle().getAttribute('aria-expanded') !== 'true') {
    act(() => toggle().click())
  }
}
function button(action: string): HTMLButtonElement {
  const found = container.querySelector<HTMLButtonElement>(
    `button[aria-label="${action} recurring wake: Check the oven"]`,
  )
  if (!found) throw new Error(`Missing ${action} button`)
  return found
}
async function click(action: string) {
  await act(async () => {
    button(action).click()
    await Promise.resolve()
  })
}

describe('RecurringWakeNotice', () => {
  test('defaults to a collapsed one-line summary and remembers expand/collapse per session', () => {
    render()
    let btn = toggle()
    expect(btn.getAttribute('aria-expanded')).toBe('false')
    expect(btn.textContent).toContain('▸')
    expect(btn.textContent).toContain('Recurring check · every 5 min · next at ')
    const panel = window.document.getElementById(btn.getAttribute('aria-controls')!)!
    expect(panel.hidden).toBe(true)
    expect(container.textContent).not.toContain('Check the oven')

    act(() => btn.click())
    expect(btn.getAttribute('aria-expanded')).toBe('true')
    expect(btn.textContent).toContain('▾')
    expect(panel.hidden).toBe(false)
    expect(panel.textContent).toContain('Check the oven')
    expect(window.localStorage.getItem('ergonaut.recurringWakes.thread-1')).toBe('open')

    // Remounting the same session remembers expanded state.
    act(() => root.unmount())
    root = createRoot(container)
    render([schedule], 'thread-1')
    btn = toggle()
    expect(btn.getAttribute('aria-expanded')).toBe('true')

    // Collapsing persists closed state.
    act(() => btn.click())
    expect(btn.getAttribute('aria-expanded')).toBe('false')
    expect(window.localStorage.getItem('ergonaut.recurringWakes.thread-1')).toBe('closed')

    // A different session starts collapsed independently.
    window.localStorage.setItem('ergonaut.recurringWakes.thread-1', 'open')
    render([schedule], 'thread-2')
    expect(toggle().getAttribute('aria-expanded')).toBe('false')
  })

  test('still toggles when localStorage is unavailable', () => {
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true,
      get() {
        throw new Error('Storage unavailable')
      },
    })
    render()
    expect(toggle().getAttribute('aria-expanded')).toBe('false')
    act(() => toggle().click())
    expect(toggle().getAttribute('aria-expanded')).toBe('true')
    expect(container.textContent).toContain('Check the oven')
    act(() => toggle().click())
    expect(toggle().getAttribute('aria-expanded')).toBe('false')
  })

  test('summarizes paused, blocked, and multiple schedules compactly', () => {
    render([{ ...schedule, status: 'paused' }])
    expect(toggle().textContent).toContain('Recurring check · paused · every 5 min')
    expect(toggle().textContent).not.toContain('next at')

    render([schedule, { ...schedule, id: 'schedule-2', note: 'Check CI', status: 'paused', interval_seconds: 600 }])
    expect(toggle().textContent).toContain('2 recurring checks · 1 paused · next at ')
  })

  test('blocked and paused schedules offer resume rather than another pause', () => {
    for (const status of ['blocked', 'paused'] as const) {
      render([{ ...schedule, status, blocked_reason: status === 'blocked' ? 'approval required' : '' }])
      expand()
      expect(button('resume').disabled).toBe(false)
      expect(container.querySelector('button[aria-label^="pause recurring wake"]')).toBeNull()
      expect(button('cancel').disabled).toBe(false)
    }
  })

  test('completed and cancelled schedules disappear completely from the panel', () => {
    for (const status of ['completed', 'cancelled'] as const) {
      render([{ ...schedule, status }])
      expect(container.innerHTML).toBe('')
    }
    // Mixed list hides finished schedules and only shows live ones.
    render([
      { ...schedule, id: 'done-1', note: 'Old check', status: 'completed' },
      { ...schedule, id: 'cancelled-1', note: 'Cancelled check', status: 'cancelled' },
      schedule,
    ])
    expect(toggle().textContent).toContain('Recurring check · every 5 min')
    expand()
    expect(container.textContent).toContain('Check the oven')
    expect(container.textContent).not.toContain('Old check')
    expect(container.textContent).not.toContain('Cancelled check')
  })

  test('shows server errors and keeps the existing status instead of faking success', async () => {
    api.controlRecurringWake = async () => {
      throw new ApiError(409, 'This schedule has expired')
    }
    render()
    expand()
    await click('pause')
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('This schedule has expired')
    expect(container.textContent).toContain('active')
    expect(button('pause').disabled).toBe(false)
  })

  test('disables duplicate controls while a request is pending', async () => {
    const { promise, resolve } = Promise.withResolvers<RecurringWake>()
    let requests = 0
    api.controlRecurringWake = () => {
      requests++
      return promise
    }
    render()
    expand()
    act(() => {
      button('pause').click()
      button('pause').click()
    })
    expect(requests).toBe(1)
    expect(button('pause').disabled).toBe(true)
    expect(button('cancel').disabled).toBe(true)
    await act(async () => {
      resolve({ ...schedule, status: 'paused' })
      await Promise.resolve()
    })
    expect(button('pause').disabled).toBe(false)
  })
})
