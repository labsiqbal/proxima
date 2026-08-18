import React from 'react'

/**
 * A small rAF critically-damped spring driving the canvas camera {x, y, k}.
 * Programmatic moves (zoom buttons, Fit, refits) retarget the spring instead of
 * teleporting: the flight always starts from the current on-screen values and
 * the current velocity, so it can be re-aimed mid-flight without a visible
 * hitch. Direct manipulation (wheel, pointerdown) cancels it instantly, and
 * prefers-reduced-motion snaps straight to the target.
 */

export type SpringView = { x: number; y: number; k: number }
export type SpringVelocity = { x: number; y: number; k: number }

const ZERO_VELOCITY: SpringVelocity = { x: 0, y: 0, k: 0 }
// Long frames (background tab, GC pause) must not slingshot the integrator.
const MAX_FRAME_DT = 0.05
const DEFAULT_FRAME_DT = 1 / 60
// Close enough to the target to snap the remainder and stop scheduling frames.
const SETTLE_DISTANCE = 0.05
const SETTLE_SCALE = 0.0005
const SETTLE_VELOCITY = 0.5
const SETTLE_SCALE_VELOCITY = 0.005

/** One semi-implicit Euler integration step of a damped spring toward `target`. */
export function springStep(
  value: number,
  target: number,
  velocity: number,
  dt: number,
  stiffness: number,
  damping: number,
): { value: number; velocity: number } {
  const acceleration = -stiffness * (value - target) - damping * velocity
  const nextVelocity = velocity + acceleration * dt
  return { value: value + nextVelocity * dt, velocity: nextVelocity }
}

export function useSpringView(initial: SpringView, options: {
  stiffness: number
  damping: number
  /** Evaluated at animate-time so a changed preference applies immediately. */
  reducedMotion: () => boolean
}) {
  const [view, setView] = React.useState(initial)
  const optionsRef = React.useRef(options)
  optionsRef.current = options
  const spring = React.useRef({
    view: initial,
    velocity: { ...ZERO_VELOCITY },
    target: null as SpringView | null,
    frame: 0,
    lastTime: 0,
  })

  const commit = React.useCallback((next: SpringView) => {
    spring.current.view = next
    setView(next)
  }, [])

  const halt = React.useCallback(() => {
    const current = spring.current
    if (current.frame) cancelAnimationFrame(current.frame)
    current.frame = 0
    current.lastTime = 0
    current.target = null
    current.velocity = { ...ZERO_VELOCITY }
  }, [])

  const tick = React.useCallback((now: number) => {
    const current = spring.current
    current.frame = 0
    const target = current.target
    if (!target) return
    const dt = current.lastTime
      ? Math.min((now - current.lastTime) / 1000, MAX_FRAME_DT)
      : DEFAULT_FRAME_DT
    current.lastTime = now
    const { stiffness, damping } = optionsRef.current
    const from = current.view
    const x = springStep(from.x, target.x, current.velocity.x, dt, stiffness, damping)
    const y = springStep(from.y, target.y, current.velocity.y, dt, stiffness, damping)
    const k = springStep(from.k, target.k, current.velocity.k, dt, stiffness, damping)
    current.velocity = { x: x.velocity, y: y.velocity, k: k.velocity }
    const settled = Math.abs(x.value - target.x) < SETTLE_DISTANCE
      && Math.abs(y.value - target.y) < SETTLE_DISTANCE
      && Math.abs(k.value - target.k) < SETTLE_SCALE
      && Math.abs(x.velocity) < SETTLE_VELOCITY
      && Math.abs(y.velocity) < SETTLE_VELOCITY
      && Math.abs(k.velocity) < SETTLE_SCALE_VELOCITY
    if (settled) {
      current.target = null
      current.lastTime = 0
      current.velocity = { ...ZERO_VELOCITY }
      commit(target)
      return
    }
    commit({ x: x.value, y: y.value, k: k.value })
    current.frame = requestAnimationFrame(tick)
  }, [commit])

  /** Fly to `target`; an explicit velocity seeds momentum (pan flings), otherwise
   *  the current velocity carries over so retargeting mid-flight stays smooth. */
  const animateTo = React.useCallback((target: SpringView, velocity?: SpringVelocity) => {
    const current = spring.current
    if (optionsRef.current.reducedMotion()) {
      halt()
      commit(target)
      return
    }
    current.target = target
    if (velocity) current.velocity = { ...velocity }
    if (!current.frame) {
      current.lastTime = 0
      current.frame = requestAnimationFrame(tick)
    }
  }, [commit, halt, tick])

  /** 1:1 manipulation (pan, wheel): cancel any flight and put the view exactly
   *  where the pointer says. */
  const setInstant = React.useCallback((next: SpringView | ((current: SpringView) => SpringView)) => {
    halt()
    commit(typeof next === 'function' ? next(spring.current.view) : next)
  }, [commit, halt])

  /** A pointer going down catches the camera mid-flight at its on-screen spot. */
  const cancelSpring = React.useCallback(() => {
    halt()
  }, [halt])

  const getView = React.useCallback(() => spring.current.view, [])

  React.useEffect(() => () => {
    if (spring.current.frame) cancelAnimationFrame(spring.current.frame)
  }, [])

  return { view, getView, animateTo, setInstant, cancelSpring }
}
