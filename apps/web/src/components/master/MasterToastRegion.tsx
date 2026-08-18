import React from 'react'
import { useMasterState } from '../../master/MasterStateProvider'
import { afterExitAnimation } from '../ui/exitAnimation'
import { ToastCard } from '../ui/Toast'

const TOAST_DURATION_MS = 7000

type ToastTimer = { remaining: number; startedAt: number; timeout: number | null }

export function MasterToastRegion({ available = true }: { available?: boolean }) {
  const { popup, toasts, actions } = useMasterState()
  const dismissToast = actions.dismissToast
  const [exitingIds, setExitingIds] = React.useState<ReadonlySet<number>>(new Set())
  const elementsRef = React.useRef(new Map<number, HTMLDivElement>())
  // Per-toast auto-dismiss timers keyed by id: one effect used to re-create
  // every timer whenever any toast changed, silently extending the older ones
  // (design-audit-2026-08-17 P2). Hover/focus pauses the countdown.
  const timersRef = React.useRef(new Map<number, ToastTimer>())

  const beginExit = React.useCallback((id: number) => {
    const timer = timersRef.current.get(id)
    if (timer?.timeout != null) window.clearTimeout(timer.timeout)
    timersRef.current.delete(id)
    setExitingIds(prev => (prev.has(id) ? prev : new Set(prev).add(id)))
    afterExitAnimation(elementsRef.current.get(id) ?? null, () => {
      elementsRef.current.delete(id)
      dismissToast(id)
    })
  }, [dismissToast])

  React.useEffect(() => {
    const timers = timersRef.current
    const ids = new Set(toasts.map(toast => toast.id))
    for (const [id, timer] of timers) {
      if (ids.has(id)) continue
      if (timer.timeout != null) window.clearTimeout(timer.timeout)
      timers.delete(id)
    }
    for (const toast of toasts) {
      if (timers.has(toast.id)) continue
      const timer: ToastTimer = { remaining: TOAST_DURATION_MS, startedAt: Date.now(), timeout: null }
      timer.timeout = window.setTimeout(() => beginExit(toast.id), timer.remaining)
      timers.set(toast.id, timer)
    }
    setExitingIds(prev => {
      const next = new Set([...prev].filter(id => ids.has(id)))
      return next.size === prev.size ? prev : next
    })
  }, [beginExit, toasts])

  React.useEffect(() => {
    const timers = timersRef.current
    return () => {
      for (const timer of timers.values()) {
        if (timer.timeout != null) window.clearTimeout(timer.timeout)
      }
      timers.clear()
    }
  }, [])

  const pause = (id: number) => {
    const timer = timersRef.current.get(id)
    if (!timer || timer.timeout == null) return
    window.clearTimeout(timer.timeout)
    timer.timeout = null
    timer.remaining = Math.max(timer.remaining - (Date.now() - timer.startedAt), 0)
  }
  const resume = (id: number) => {
    const timer = timersRef.current.get(id)
    if (!timer || timer.timeout != null) return
    timer.startedAt = Date.now()
    timer.timeout = window.setTimeout(() => beginExit(id), timer.remaining)
  }

  if (!available || popup.open || !toasts.length) return null

  return (
    <section className="toast-region at-top-right" aria-label="Master notifications">
      {toasts.map(toast => (
        <ToastCard
          key={toast.id}
          tone={toast.tone}
          priority={toast.priority}
          title={toast.title}
          body={toast.body}
          dismissLabel={`Dismiss ${toast.title}`}
          exiting={exitingIds.has(toast.id)}
          rootRef={el => {
            if (el) elementsRef.current.set(toast.id, el)
            else elementsRef.current.delete(toast.id)
          }}
          onPointerEnter={() => pause(toast.id)}
          onPointerLeave={() => resume(toast.id)}
          onFocus={() => pause(toast.id)}
          onBlur={() => resume(toast.id)}
          onDismiss={() => beginExit(toast.id)}
        />
      ))}
    </section>
  )
}
