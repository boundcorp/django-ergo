import { useId, useRef, useState } from 'react'
import { api, type RecurringWake, type RecurringWakeAction } from '../api'
import { usePersistedFlag } from '../persistedFlag'
import { clock } from '../time'

export function isLiveRecurringWake(schedule: RecurringWake): boolean {
  return schedule.status !== 'completed' && schedule.status !== 'cancelled'
}

function formatInterval(seconds: number): string {
  if (seconds % 3600 === 0 && seconds >= 3600) return `${seconds / 3600} h`
  if (seconds % 60 === 0) return `${seconds / 60} min`
  return `${seconds} sec`
}

function earliestNextRun(schedules: RecurringWake[]): string | null {
  let best: { iso: string; ms: number } | null = null
  for (const schedule of schedules) {
    if (schedule.status !== 'active' || !schedule.next_run_at) continue
    const ms = new Date(schedule.next_run_at).getTime()
    if (!Number.isNaN(ms) && (!best || ms < best.ms)) best = { iso: schedule.next_run_at, ms }
  }
  return best?.iso ?? null
}

function summaryText(schedules: RecurringWake[]): { lead: string; detail: string } {
  if (schedules.length === 1) {
    const [only] = schedules
    const interval = `every ${formatInterval(only.interval_seconds)}`
    if (only.status === 'active') {
      const next = only.next_run_at ? ` · next at ${clock(only.next_run_at)}` : ''
      return { lead: 'Recurring check', detail: `${interval}${next}` }
    }
    return { lead: 'Recurring check', detail: `${only.status} · ${interval}` }
  }
  const parts: string[] = []
  const blocked = schedules.filter(s => s.status === 'blocked').length
  const paused = schedules.filter(s => s.status === 'paused').length
  if (blocked) parts.push(blocked === schedules.length ? 'blocked' : `${blocked} blocked`)
  if (paused) parts.push(paused === schedules.length ? 'paused' : `${paused} paused`)
  const next = earliestNextRun(schedules)
  if (next) parts.push(`next at ${clock(next)}`)
  return { lead: `${schedules.length} recurring checks`, detail: parts.join(' · ') }
}

function ExactTime({ value }: { value: string }) {
  return <time dateTime={value}>{new Date(value).toISOString().replace('T', ' ').replace('.000Z', ' UTC')}</time>
}

function Schedule({
  sessionId,
  schedule,
  onChange,
}: {
  sessionId: string
  schedule: RecurringWake
  onChange: (schedule: RecurringWake) => void
}) {
  const [pending, setPending] = useState<RecurringWakeAction | null>(null)
  const [error, setError] = useState('')
  const submitting = useRef(false)
  const terminal = !isLiveRecurringWake(schedule)
  async function control(action: RecurringWakeAction) {
    if (submitting.current) return
    submitting.current = true
    setPending(action)
    setError('')
    try {
      onChange(await api.controlRecurringWake(sessionId, schedule.id, action))
    } catch (e) {
      setError(`Could not ${action} recurring wake: ${e instanceof Error ? e.message : String(e)}`)
    } finally {
      submitting.current = false
      setPending(null)
    }
  }
  const interval = formatInterval(schedule.interval_seconds)
  return (
    <li className="rounded-card border border-stroke bg-surface px-3 py-2">
      <p className="break-words font-medium text-ink">{schedule.note}</p>
      <p>
        <strong className="capitalize">{schedule.status}</strong> · Every {interval} · {schedule.occurrences}
        {schedule.max_occurrences != null ? ` / ${schedule.max_occurrences}` : ''} occurrences
      </p>
      {schedule.next_run_at && schedule.status === 'active' && (
        <p>
          Next run: <ExactTime value={schedule.next_run_at} />
        </p>
      )}
      {schedule.expires_at && (
        <p>
          Expires: <ExactTime value={schedule.expires_at} />
        </p>
      )}
      <p>
        {schedule.periodic_checkins
          ? 'Periodic check-ins: reports even when unchanged.'
          : 'Quiet: reports only when something changes.'}
      </p>
      {schedule.blocked_reason && <p className="text-ink">Blocked: {schedule.blocked_reason}</p>}
      {!terminal && (
        <div className="mt-1 flex gap-3">
          {(schedule.status === 'active' ? ['pause', 'cancel'] : ['resume', 'cancel']).map(action => (
            <button
              key={action}
              type="button"
              className="capitalize underline disabled:opacity-50"
              disabled={pending !== null}
              aria-label={`${action} recurring wake: ${schedule.note}`}
              onClick={() => control(action as RecurringWakeAction)}
            >
              {pending === action ? `${action}…` : action}
            </button>
          ))}
        </div>
      )}
      {error && (
        <p role="alert" className="mt-1 text-ink">
          {error}
        </p>
      )}
    </li>
  )
}

export function RecurringWakeNotice({
  sessionId,
  schedules,
  onChange,
}: {
  sessionId: string
  schedules: RecurringWake[]
  onChange: (schedule: RecurringWake) => void
}) {
  const panelId = useId()
  const [open, setOpen] = usePersistedFlag(
    sessionId ? `ergonaut.recurringWakes.${sessionId}` : 'ergonaut.recurringWakes',
  )
  const live = schedules.filter(isLiveRecurringWake)
  if (!live.length) return null
  const { lead, detail } = summaryText(live)
  const hasBlocked = live.some(s => s.status === 'blocked')
  return (
    <section aria-label="Recurring thread wakes" className="mx-4 mt-2 text-xs text-muted">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen(!open)}
        data-testid="recurring-wake-toggle"
        className={`flex w-full min-w-0 items-center gap-1.5 rounded-card border px-2.5 py-1.5 text-left leading-tight hover:bg-raised ${
          hasBlocked ? 'border-warning bg-amber-tint text-warning' : 'border-stroke bg-surface text-muted'
        }`}
      >
        <span aria-hidden="true" className="shrink-0">
          {open ? '▾' : '▸'}
        </span>
        <span className="min-w-0 flex-1 truncate">
          <span className={`font-medium ${hasBlocked ? 'text-warning' : 'text-ink'}`}>{lead}</span>
          {detail ? ` · ${detail}` : ''}
        </span>
      </button>
      <div id={panelId} hidden={!open} className="mt-1.5" data-testid="recurring-wake-panel">
        {open && (
          <ul
            tabIndex={0}
            aria-label="Recurring wake schedules"
            className="flex max-h-48 flex-col gap-1.5 overflow-y-auto overscroll-contain"
          >
            {live.map(schedule => (
              <Schedule key={schedule.id} sessionId={sessionId} schedule={schedule} onChange={onChange} />
            ))}
          </ul>
        )}
      </div>
    </section>
  )
}
