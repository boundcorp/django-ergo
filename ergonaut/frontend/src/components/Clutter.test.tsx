import { expect, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import type { AttachmentFile, SentCard } from '../api'
import { BotFiles } from './Transcript'
import { ThreadCard } from './Threads'

const link = (number: number) => ({
  id: String(number),
  url: `https://example.com/${number}`,
  repo: 'org/repo',
  number,
  title: `PR ${number}`,
  state: 'open' as const,
  checks: '' as const,
})
const file = (number: number): AttachmentFile => ({
  id: String(number),
  filename: `PR ${number}`,
  media_type: 'text/plain',
  kind: 'document',
  size: 0,
  source: 'bot',
  message_sequence: null,
  pinned: false,
  view: '',
  created_at: '',
  updated_at: '',
  link: link(number),
})
test('bot PR files start behind a single disclosure', () => {
  const html = renderToStaticMarkup(<BotFiles files={[file(1), file(2), file(3)]} />)
  expect(html).toContain('3 PRs')
  expect(html).toContain('3 open')
  expect(html).not.toContain('repo#1')
})
test('thread cards cap PR chips at two', () => {
  const card = {
    status: 'done',
    text: 'Task',
    reply: '',
    thread: { id: 's', bot: 'bot', title: 'Thread' },
    prs: [link(1), link(2), link(3)],
  } as SentCard
  const html = renderToStaticMarkup(
    <MemoryRouter>
      <ThreadCard card={card} />
    </MemoryRouter>,
  )
  expect(html).toContain('repo#1')
  expect(html).toContain('repo#2')
  expect(html).not.toContain('repo#3')
  expect(html).toContain('+1 more')
})
