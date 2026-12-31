import { afterEach, expect, test } from 'bun:test'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { Window } from 'happy-dom'
import { api, type AttachmentFile } from '../api'
import Files from './Files'

const original = api.attachments
const win = new Window({ url: 'http://localhost' })
Object.assign(globalThis, {
  window: win,
  document: win.document,
  navigator: win.navigator,
  HTMLElement: win.HTMLElement,
  Event: win.Event,
  MouseEvent: win.MouseEvent,
  IS_REACT_ACT_ENVIRONMENT: true,
})
const container = win.document.createElement('div')
win.document.body.append(container)
const root = createRoot(container)
afterEach(() => {
  act(() => root.unmount())
  api.attachments = original
  win.happyDOM.close()
})
const file = (id: string, extra: Partial<AttachmentFile> = {}): AttachmentFile => ({
  id,
  filename: `${id}.txt`,
  media_type: 'text/plain',
  kind: 'document',
  size: 1,
  source: 'bot',
  message_sequence: null,
  pinned: false,
  view: 'text',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  ...extra,
})
const pr = (id: string, state: string) =>
  file(id, {
    link: {
      id,
      url: `https://example.com/${id}`,
      repo: 'org/repo',
      number: 1,
      title: id,
      state,
      checks: '',
    } as AttachmentFile['link'],
  })
async function click(label: string) {
  const button = [...container.querySelectorAll('button')].find(b => b.textContent?.includes(label))
  if (!button) throw new Error(`Missing ${label}`)
  await act(async () => button.dispatchEvent(new win.MouseEvent('click', { bubbles: true }) as unknown as MouseEvent))
}
test('scopes files, separates PRs and expands shared and closed groups', async () => {
  const calls: string[][] = []
  const shared = file('shared', {
    shared_from: { session_id: 'other', label: 'Other chat', message_id: 'm', shared_at: '2026-01-01T00:00:00Z' },
  })
  api.attachments = async (_id, tags = []) => {
    calls.push(tags)
    return [file('own'), shared, pr('active', 'open'), pr('finished', 'merged')]
  }
  await act(async () =>
    root.render(
      <Files
        sessionId="s"
        refreshKey={0}
        activeTags={['topic']}
        tagLabels={[{ slug: 'topic', label: 'Topic' }]}
        onPinsChanged={() => {}}
        onView={() => {}}
        onClose={() => {}}
      />,
    ),
  )
  expect(calls[0]).toEqual(['topic'])
  expect(container.textContent).toContain('Files · 2')
  expect(container.textContent).toContain('PRs · 1 open')
  expect(container.textContent).not.toContain('shared.txt')
  await click('Shared from other chats')
  expect(container.textContent).toContain('shared.txt')
  await click('PRs ·')
  expect(container.textContent).toContain('active')
  expect(container.textContent).not.toContain('finished')
  await click('Merged & closed')
  expect(container.textContent).toContain('finished')
  await click('All in chat')
  expect(calls.at(-1)).toEqual([])
})
