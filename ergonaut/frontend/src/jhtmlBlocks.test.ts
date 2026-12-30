import { describe, expect, test } from 'bun:test'
import fs from 'node:fs'
import path from 'node:path'

// Extract the static ACTION_BUTTON_SCRIPT and FILTER_BAR_SCRIPT directly from
// src/django_ergo/bots/pages.py so tests verify the exact shipped JS handlers.
const pagesPy = fs.readFileSync(path.resolve(import.meta.dir, '../../../src/django_ergo/bots/pages.py'), 'utf8')

function extractScript(name: string): string {
  const match = pagesPy.match(new RegExp(`${name}\\s*=\\s*r"""<script>([\\s\\S]*?)</script>"""`))
  if (!match) throw new Error(`Could not extract ${name} from pages.py`)
  return match[1]
}

const ACTION_SCRIPT = extractScript('ACTION_BUTTON_SCRIPT')
const FILTER_SCRIPT = extractScript('FILTER_BAR_SCRIPT')

type Listener = (event: unknown) => unknown

class FakeClassList {
  private set = new Set<string>()
  add(name: string) {
    this.set.add(name)
  }
  remove(name: string) {
    this.set.delete(name)
  }
  contains(name: string) {
    return this.set.has(name)
  }
}

class FakeElement {
  tagName: string
  id = ''
  className = ''
  textContent = ''
  value = ''
  hidden = false
  disabled = false
  dataset: Record<string, string> = {}
  attributes: Record<string, string> = {}
  children: FakeElement[] = []
  parent: FakeElement | null = null
  classList = new FakeClassList()

  constructor(tagName: string) {
    this.tagName = tagName.toUpperCase()
  }

  appendChild(child: FakeElement) {
    child.parent = this
    this.children.push(child)
    return child
  }

  setAttribute(name: string, val: string) {
    this.attributes[name] = String(val)
    if (name.startsWith('data-')) {
      const camel = name.slice(5).replace(/-([a-z])/g, (_, c: string) => c.toUpperCase())
      this.dataset[camel] = String(val)
    }
  }

  removeAttribute(name: string) {
    delete this.attributes[name]
  }

  hasAttribute(name: string) {
    return name in this.attributes
  }

  matches(selector: string): boolean {
    if (selector === 'tbody tr') {
      return this.tagName === 'TR' && this.parent?.tagName === 'TBODY'
    }
    if (selector === 'td[data-ergo-col]') {
      return this.tagName === 'TD' && 'ergoCol' in this.dataset
    }
    if (selector === 'td:not([data-ergo-actions])') {
      return this.tagName === 'TD' && !('ergoActions' in this.dataset)
    }
    if (selector === 'select[data-ergo-filter-field][data-ergo-auto-options="true"]') {
      return this.tagName === 'SELECT' && 'ergoFilterField' in this.dataset && this.dataset.ergoAutoOptions === 'true'
    }
    if (selector === 'select[data-ergo-filter-field]') {
      return this.tagName === 'SELECT' && 'ergoFilterField' in this.dataset
    }
    if (selector.startsWith('.')) return this.className.split(/\s+/).includes(selector.slice(1))
    const attrMatch = selector.match(/^\[([a-z0-9-]+)\]$/)
    if (attrMatch) return attrMatch[1] in this.attributes || this.toCamel(attrMatch[1]) in this.dataset
    return false
  }

  private toCamel(name: string) {
    return name.replace(/^data-/, '').replace(/-([a-z])/g, (_, c: string) => c.toUpperCase())
  }

  closest(selector: string): FakeElement | null {
    let cur: FakeElement | null = this
    while (cur) {
      if (cur.matches(selector)) return cur
      cur = cur.parent
    }
    return null
  }

  querySelectorAll(selector: string): FakeElement[] {
    const out: FakeElement[] = []
    const walk = (node: FakeElement) => {
      for (const child of node.children) {
        if (child.matches(selector)) out.push(child)
        walk(child)
      }
    }
    walk(this)
    return out
  }

  querySelector(selector: string): FakeElement | null {
    return this.querySelectorAll(selector)[0] ?? null
  }
}

function createDoc() {
  const root = new FakeElement('html')
  const listeners: Record<string, Listener[]> = {}
  const doc = {
    readyState: 'complete',
    root,
    addEventListener(type: string, fn: Listener) {
      ;(listeners[type] ??= []).push(fn)
    },
    async dispatch(type: string, target: FakeElement) {
      for (const fn of listeners[type] ?? []) {
        await fn({ target })
      }
    },
    createElement(tag: string) {
      return new FakeElement(tag)
    },
    getElementById(id: string) {
      const walk = (node: FakeElement): FakeElement | null => {
        if (node.id === id) return node
        for (const c of node.children) {
          const found = walk(c)
          if (found) return found
        }
        return null
      }
      return walk(root)
    },
    querySelectorAll(selector: string) {
      return root.querySelectorAll(selector)
    },
  }
  return doc
}

describe('ACTION_BUTTON_SCRIPT', () => {
  function runScript(
    doc: ReturnType<typeof createDoc>,
    opts: { confirmResult?: boolean; callFn: (n: string, a: unknown) => Promise<unknown> },
  ) {
    let reloads = 0
    const win: Record<string, unknown> = {
      confirm: () => opts.confirmResult ?? true,
    }
    const ergo = {
      call: opts.callFn,
      reload: () => {
        reloads++
      },
    }
    const fn = new Function('window', 'document', 'ergo', ACTION_SCRIPT)
    fn(win, doc, ergo)
    return { reloads: () => reloads }
  }

  test('disables with loading state, calls ergo.call, and refreshes by default', async () => {
    const doc = createDoc()
    const control = new FakeElement('span')
    control.className = 'ergo-action-control'
    const btn = new FakeElement('button')
    btn.setAttribute('data-ergo-action-button', 'sync_items')
    btn.setAttribute('data-ergo-args', JSON.stringify({ scope: 'all' }))
    btn.setAttribute('data-ergo-refresh', 'true')
    const err = new FakeElement('span')
    err.setAttribute('data-ergo-action-error', '')
    err.hidden = true
    control.appendChild(btn)
    control.appendChild(err)
    doc.root.appendChild(control)

    const calls: [string, unknown][] = []
    let busyDuringCall = false
    const runtime = runScript(doc, {
      callFn: async (name, args) => {
        busyDuringCall = btn.disabled && btn.classList.contains('is-loading') && btn.attributes['aria-busy'] === 'true'
        calls.push([name, args])
        return { message: 'Synced' }
      },
    })

    await doc.dispatch('click', btn)
    expect(busyDuringCall).toBe(true)
    expect(calls).toEqual([['sync_items', { scope: 'all' }]])
    expect(runtime.reloads()).toBe(1)
    expect(btn.disabled).toBe(false)
    expect(btn.classList.contains('is-loading')).toBe(false)
    expect(err.hidden).toBe(true)
  })

  test('respects confirm cancel and displays inline error on rejection', async () => {
    const doc = createDoc()
    const control = new FakeElement('span')
    control.className = 'ergo-action-control'
    const btn = new FakeElement('button')
    btn.setAttribute('data-ergo-action-button', 'purge')
    btn.setAttribute('data-ergo-confirm', 'Are you sure?')
    btn.setAttribute('data-ergo-refresh', 'true')
    const err = new FakeElement('span')
    err.setAttribute('data-ergo-action-error', '')
    err.hidden = true
    control.appendChild(btn)
    control.appendChild(err)
    doc.root.appendChild(control)

    let called = 0
    runScript(doc, {
      confirmResult: false,
      callFn: async () => {
        called++
        return {}
      },
    })
    await doc.dispatch('click', btn)
    expect(called).toBe(0)

    const doc2 = createDoc()
    const control2 = new FakeElement('span')
    control2.className = 'ergo-action-control'
    const btn2 = new FakeElement('button')
    btn2.setAttribute('data-ergo-action-button', 'purge')
    btn2.setAttribute('data-ergo-refresh', 'true')
    const err2 = new FakeElement('span')
    err2.setAttribute('data-ergo-action-error', '')
    err2.hidden = true
    control2.appendChild(btn2)
    control2.appendChild(err2)
    doc2.root.appendChild(control2)

    const rt2 = runScript(doc2, {
      callFn: async () => {
        throw new Error('Permission denied')
      },
    })
    await doc2.dispatch('click', btn2)
    expect(rt2.reloads()).toBe(0)
    expect(err2.hidden).toBe(false)
    expect(err2.textContent).toBe('Permission denied')
    expect(btn2.disabled).toBe(false)
  })
})

describe('FILTER_BAR_SCRIPT', () => {
  test('auto-populates options, filters by search + field, shows empty state, and resets', async () => {
    const doc = createDoc()

    const bar = new FakeElement('div')
    bar.className = 'ergo-filter-bar'
    bar.setAttribute('data-ergo-filter-bar', '')
    bar.setAttribute('data-ergo-target', 'houses')

    const search = new FakeElement('input')
    search.setAttribute('data-ergo-filter-search', '')
    const select = new FakeElement('select')
    select.setAttribute('data-ergo-filter-field', 'status')
    select.setAttribute('data-ergo-auto-options', 'true')
    const allOpt = new FakeElement('option')
    allOpt.value = ''
    allOpt.textContent = 'All'
    select.appendChild(allOpt)

    const clear = new FakeElement('button')
    clear.setAttribute('data-ergo-filter-clear', '')
    clear.disabled = true

    const count = new FakeElement('span')
    count.setAttribute('data-ergo-filter-count', '')

    bar.appendChild(search)
    bar.appendChild(select)
    bar.appendChild(clear)
    bar.appendChild(count)
    doc.root.appendChild(bar)

    const tableWrap = new FakeElement('div')
    tableWrap.id = 'houses'
    const table = new FakeElement('table')
    const tbody = new FakeElement('tbody')

    const makeRow = (addr: string, status: string) => {
      const tr = new FakeElement('tr')
      const td1 = new FakeElement('td')
      td1.setAttribute('data-ergo-col', 'address')
      td1.setAttribute('data-ergo-val', addr)
      td1.textContent = addr
      const td2 = new FakeElement('td')
      td2.setAttribute('data-ergo-col', 'status')
      td2.setAttribute('data-ergo-val', status)
      td2.textContent = status
      const tdAct = new FakeElement('td')
      tdAct.setAttribute('data-ergo-actions', '')
      tdAct.textContent = 'Edit Delete'
      tr.appendChild(td1)
      tr.appendChild(td2)
      tr.appendChild(tdAct)
      return tr
    }

    const r1 = makeRow('12 Oak St', 'visited')
    const r2 = makeRow('9 Elm Ave', ' new ')
    const r3 = makeRow('4 Pine Rd', 'visited')
    tbody.appendChild(r1)
    tbody.appendChild(r2)
    tbody.appendChild(r3)
    table.appendChild(tbody)
    tableWrap.appendChild(table)

    const empty = new FakeElement('p')
    empty.setAttribute('data-ergo-filter-empty', '')
    empty.hidden = true
    tableWrap.appendChild(empty)
    doc.root.appendChild(tableWrap)

    const win: Record<string, unknown> = { location: { search: '', pathname: '/', hash: '' }, history: {} }
    const fn = new Function('window', 'document', FILTER_SCRIPT)
    fn(win, doc)

    // Auto-populated sorted unique options
    expect(select.children.map(o => o.value)).toEqual(['', 'new', 'visited'])

    select.value = 'new'
    await doc.dispatch('change', select)
    expect([r1.hidden, r2.hidden, r3.hidden]).toEqual([true, false, true])
    select.value = ''

    // Search for "delete" should NOT match action column text
    search.value = 'delete'
    await doc.dispatch('input', search)
    expect([r1.hidden, r2.hidden, r3.hidden]).toEqual([true, true, true])
    expect(empty.hidden).toBe(false)
    expect(count.textContent).toBe('Showing 0 of 3')
    expect(clear.disabled).toBe(false)

    // Search "oak" + status "visited"
    search.value = 'oak'
    select.value = 'visited'
    await doc.dispatch('change', select)
    expect([r1.hidden, r2.hidden, r3.hidden]).toEqual([false, true, true])
    expect(empty.hidden).toBe(true)
    expect(count.textContent).toBe('Showing 1 of 3')

    // Clear resets everything
    await doc.dispatch('click', clear)
    expect(search.value).toBe('')
    expect(select.value).toBe('')
    expect([r1.hidden, r2.hidden, r3.hidden]).toEqual([false, false, false])
    expect(clear.disabled).toBe(true)
    expect(count.textContent).toBe('')
  })

  test('persists and restores each target independently', async () => {
    const doc = createDoc()
    function makeBar(id: string) {
      const bar = new FakeElement('div')
      bar.setAttribute('data-ergo-filter-bar', '')
      bar.setAttribute('data-ergo-target', id)
      const search = new FakeElement('input')
      search.setAttribute('data-ergo-filter-search', '')
      const select = new FakeElement('select')
      select.setAttribute('data-ergo-filter-field', 'status')
      select.setAttribute('data-ergo-auto-options', 'true')
      const clear = new FakeElement('button')
      clear.setAttribute('data-ergo-filter-clear', '')
      bar.appendChild(search)
      bar.appendChild(select)
      bar.appendChild(clear)
      doc.root.appendChild(bar)
      const target = new FakeElement('div')
      target.id = id
      const tbody = new FakeElement('tbody')
      const row = new FakeElement('tr')
      const cell = new FakeElement('td')
      cell.setAttribute('data-ergo-col', 'status')
      cell.setAttribute('data-ergo-val', ' new ')
      cell.textContent = 'new'
      row.appendChild(cell)
      tbody.appendChild(row)
      target.appendChild(tbody)
      doc.root.appendChild(target)
      return { bar, search, select, clear, row }
    }
    const first = makeBar('first')
    const second = makeBar('second')
    const location = {
      search: '?first__q=new&first__f_status=new&second__q=new&second__f_status=new&other=keep',
      pathname: '/',
      hash: '',
    }
    const win = {
      location,
      history: {
        replaceState: (_state: unknown, _title: string, url: string) => {
          location.search = new URL(url, 'https://example.test').search
        },
      },
    }
    new Function('window', 'document', FILTER_SCRIPT)(win, doc)
    expect([first.search.value, first.select.value, second.search.value, second.select.value]).toEqual([
      'new',
      'new',
      'new',
      'new',
    ])
    expect([first.row.hidden, second.row.hidden]).toEqual([false, false])
    first.search.value = 'missing'
    await doc.dispatch('input', first.search)
    expect([first.row.hidden, second.row.hidden]).toEqual([true, false])
    let params = new URLSearchParams(location.search)
    expect(params.get('first__q')).toBe('missing')
    expect(params.get('second__q')).toBe('new')
    expect(params.get('second__f_status')).toBe('new')
    await doc.dispatch('click', first.clear)
    params = new URLSearchParams(location.search)
    expect(params.has('first__q')).toBe(false)
    expect(params.has('first__f_status')).toBe(false)
    expect(params.get('second__q')).toBe('new')
    expect(params.get('second__f_status')).toBe('new')
    expect(params.get('other')).toBe('keep')
    expect([first.row.hidden, second.row.hidden]).toEqual([false, false])
    expect([second.search.value, second.select.value]).toEqual(['new', 'new'])
  })
})
