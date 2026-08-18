// Symmetric enter/exit (design-audit-2026-08-17 C4): components keep a closing
// node mounted with its .is-exiting class, then call this to unmount after the
// exit animation ends. Instant when the user prefers reduced motion or when no
// exit animation applies (jsdom tests never load stylesheets).
export function afterExitAnimation(element: HTMLElement | null, done: () => void): () => void {
  const reducedMotion = typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  const durationMs = element ? parseFloat(window.getComputedStyle(element).animationDuration) * 1000 : 0
  if (!element || reducedMotion || !Number.isFinite(durationMs) || durationMs < 1) {
    done()
    return () => {}
  }
  let finished = false
  const finish = () => {
    if (finished) return
    finished = true
    element.removeEventListener('animationend', onEnd)
    window.clearTimeout(fallback)
    done()
  }
  const onEnd = () => finish()
  element.addEventListener('animationend', onEnd)
  // Safety net (~200ms at --t-fast) if the animation never ends - display:none,
  // a class swap, or a browser that skipped it.
  const fallback = window.setTimeout(finish, durationMs + 60)
  return () => {
    finished = true
    element.removeEventListener('animationend', onEnd)
    window.clearTimeout(fallback)
  }
}
