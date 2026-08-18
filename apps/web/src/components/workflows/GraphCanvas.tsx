import React from 'react'
import type { GraphJob, GraphNodeState, Profile, WorkflowGraph } from '../../types'
import { lastOutputLine } from '../tasks/planProjection'
import { layoutGraph } from '../../screens/graphLayout'
import type { GraphLayout } from '../../screens/graphLayout'
import { useSpringView } from './useSpringView'

// The one dependency canvas (extracted from GraphScreen for slice 3): the
// Workflows editor renders it editable, and the Tasks screen reuses it as the
// read-only "graph projection" of a branching plan — two projections, one
// object, one canvas.

export function stateFor(job: GraphJob, nodeId: string): GraphNodeState | undefined {
  return job.node_states.find(state => state.node_id === nodeId)
}

/** Human label for a job/node status chip. Proper-cased so CSS need not
 *  capitalize every word (which mangled multi-word plan labels like
 *  "Ready to approve" into "Ready To Approve"). */
export function statusLabel(status: GraphJob['status'] | GraphNodeState['status']): string {
  switch (status) {
    case 'pending': return 'Pending'
    case 'ready': return 'Ready'
    case 'queued': return 'Queued'
    case 'running': return 'Running'
    case 'review': return 'Review'
    case 'done': return 'Done'
    case 'failed': return 'Failed'
    case 'cancelled': return 'Cancelled'
    case 'stale': return 'Stale'
    default: {
      const raw = String(status).replaceAll('_', ' ')
      return raw ? raw.charAt(0).toUpperCase() + raw.slice(1) : raw
    }
  }
}

const ZOOM_MIN = 0.35
const ZOOM_MAX = 2.5
const FIT_ZOOM_MIN = 0.01
const HANDLE_RADIUS = 6
// Camera spring: critically damped (damping ratio 1) with a ~0.3s response, so
// programmatic camera moves (zoom buttons, Fit, refits) glide from wherever the
// view currently is instead of teleporting.
const VIEW_SPRING_RESPONSE = 0.3
const VIEW_SPRING_STIFFNESS = (2 * Math.PI / VIEW_SPRING_RESPONSE) ** 2
const VIEW_SPRING_DAMPING = 2 * Math.sqrt(VIEW_SPRING_STIFFNESS)
// A click stays a click: only this much pointer travel converts it into a drag.
const DRAG_HYSTERESIS_PX = 10
// Pan overshoot past the canvas edges tracks with diminishing resistance.
const RUBBER_BAND_RESISTANCE = 0.35
// Fling: velocity from the last few moves, projected this far out on release.
const PAN_TRAIL_LENGTH = 3
const PAN_MOMENTUM_SECONDS = 0.15
const PAN_FLING_MAX_VELOCITY = 4000
// Wheel zoom: exponential step per pixel, plus the pixel height of one
// line-mode delta (Firefox reports wheel deltas in lines, not pixels).
const ZOOM_WHEEL_SPEED = 0.0015
const WHEEL_LINE_HEIGHT = 16

export type CanvasView = { x: number; y: number; k: number }
type Point = { x: number; y: number }
type Viewport = { width: number; height: number }
export type CanvasIntent =
  | { mode: 'fit' }
  | { mode: 'manual'; k: number; focus: Point }

/** Pointer gesture in progress. The canvas can only be doing one at a time.
 *  `node-pending` is the hysteresis window: the pointer is down on a node
 *  (selection already happened) but has not travelled far enough to drag it. */
type Gesture =
  | { kind: 'pan'; from: Point; origin: Point }
  | { kind: 'node-pending'; nodeId: string; down: Point; grab: Point }
  | { kind: 'node'; nodeId: string; grab: Point }
  | { kind: 'link'; from: string }
  | null

function edgePath(from: Point, to: Point): string {
  const bend = Math.max(36, (to.x - from.x) / 2)
  return `M ${from.x} ${from.y} C ${from.x + bend} ${from.y}, ${to.x - bend} ${to.y}, ${to.x} ${to.y}`
}

function clamp(value: number, low: number, high: number): number {
  return Math.min(high, Math.max(low, value))
}

function fitScale(viewport: Viewport, layout: GraphLayout): number {
  if (!viewport.width || !viewport.height || !layout.width || !layout.height) {
    return 1
  }
  return clamp(
    Math.min(viewport.width / layout.width, viewport.height / layout.height),
    FIT_ZOOM_MIN,
    ZOOM_MAX,
  )
}

function centeredFit(viewport: Viewport, layout: GraphLayout, k: number): CanvasView {
  return {
    k,
    x: (viewport.width - layout.width * k) / 2 - layout.x * k,
    y: (viewport.height - layout.height * k) / 2 - layout.y * k,
  }
}

/** The resting range for a view at scale `k`: pan offsets that keep every node
 *  reachable on screen. When the graph is smaller than the viewport the range
 *  collapses to a single centered point, so lo/hi come pre-sorted. */
function viewBounds(viewport: Viewport, layout: GraphLayout, k: number) {
  const minX = -layout.x * k
  const maxX = viewport.width - (layout.x + layout.width) * k
  const minY = -layout.y * k
  const maxY = viewport.height - (layout.y + layout.height) * k
  return {
    loX: Math.min(minX, maxX),
    hiX: Math.max(minX, maxX),
    loY: Math.min(minY, maxY),
    hiY: Math.max(minY, maxY),
  }
}

/** Hard limits for a resting view — where the camera may come to a stop. */
export function clampViewToBounds(view: CanvasView, viewport: Viewport, layout: GraphLayout): CanvasView {
  const bounds = viewBounds(viewport, layout, view.k)
  return {
    k: view.k,
    x: clamp(view.x, bounds.loX, bounds.hiX),
    y: clamp(view.y, bounds.loY, bounds.hiY),
  }
}

/** While the pointer is down, panning past the edge is allowed but resisted, so
 *  the boundary reads as a rubber band rather than a wall. Release springs the
 *  view back inside via clampViewToBounds. */
export function rubberBandView(view: CanvasView, viewport: Viewport, layout: GraphLayout): CanvasView {
  const bounds = viewBounds(viewport, layout, view.k)
  const resist = (value: number, low: number, high: number) => (
    value < low ? low + (value - low) * RUBBER_BAND_RESISTANCE
      : value > high ? high + (value - high) * RUBBER_BAND_RESISTANCE
        : value
  )
  return {
    k: view.k,
    x: resist(view.x, bounds.loX, bounds.hiX),
    y: resist(view.y, bounds.loY, bounds.hiY),
  }
}

/** Topmost node under a graph point (later nodes paint over earlier ones). */
function hitTestNode(layout: GraphLayout, point: Point): string | null {
  for (let index = layout.nodes.length - 1; index >= 0; index -= 1) {
    const node = layout.nodes[index]
    if (point.x >= node.x && point.x <= node.x + node.width
      && point.y >= node.y && point.y <= node.y + node.height) {
      return node.id
    }
  }
  return null
}

/**
 * Remember the graph point under the viewport centre, plus the owner's preferred
 * scale. Automatic refits may temporarily constrain either one to keep every node
 * visible, but the stored intent is unchanged and returns when space allows.
 */
export function captureCanvasIntent(view: CanvasView, viewport: Viewport): Extract<CanvasIntent, { mode: 'manual' }> {
  return {
    mode: 'manual',
    k: view.k,
    focus: {
      x: (viewport.width / 2 - view.x) / view.k,
      y: (viewport.height / 2 - view.y) / view.k,
    },
  }
}

/**
 * Derive the transform for a resized canvas. Fit mode frames the whole graph.
 * Manual mode preserves the owner's focal point and preferred zoom whenever the
 * new viewport permits it, constraining only as much as full visibility requires.
 */
export function refitGraphView(
  viewport: Viewport,
  layout: GraphLayout,
  intent: CanvasIntent,
): CanvasView {
  const fitK = fitScale(viewport, layout)
  if (intent.mode === 'fit') return centeredFit(viewport, layout, fitK)

  const k = Math.min(intent.k, fitK)
  const preferredX = viewport.width / 2 - intent.focus.x * k
  const preferredY = viewport.height / 2 - intent.focus.y * k
  const bounds = viewBounds(viewport, layout, k)

  return {
    k,
    x: clamp(preferredX, bounds.loX, bounds.hiX),
    y: clamp(preferredY, bounds.loY, bounds.hiY),
  }
}

function sameView(left: CanvasView, right: CanvasView): boolean {
  const epsilon = 0.001
  return Math.abs(left.x - right.x) < epsilon
    && Math.abs(left.y - right.y) < epsilon
    && Math.abs(left.k - right.k) < epsilon
}

export function GraphCanvas({ job, plan, profiles, selectedId, onSelect, onDeselect, editable, onMoveNode, onConnect, onDisconnect, onAddNode, onAddScript, onAddTrigger, hasTrigger }: {
  job: GraphJob
  plan: WorkflowGraph
  profiles: Profile[]
  selectedId: string | null
  onSelect: (nodeId: string) => void
  /** Fired when the background is clicked — closing the inspector by clicking away. */
  onDeselect: () => void
  editable: boolean
  onMoveNode: (nodeId: string, x: number, y: number) => void
  onConnect: (from: string, to: string) => void
  onDisconnect: (from: string, to: string) => void
  onAddNode: () => void
  onAddScript: () => void
  onAddTrigger: () => void
  hasTrigger: boolean
}) {
  const layout = React.useMemo(() => layoutGraph(plan), [plan])
  const positions = React.useMemo(
    () => new Map(layout.nodes.map(node => [node.id, node])),
    [layout.nodes],
  )
  const svgRef = React.useRef<SVGSVGElement | null>(null)
  // Snap when motion is reduced — or when the preference can't be read at all
  // (jsdom, ancient browsers): animating is the enhancement, never the default.
  const reducedMotion = React.useCallback(
    () => typeof window.matchMedia !== 'function'
      || window.matchMedia('(prefers-reduced-motion: reduce)').matches,
    [],
  )
  const { view, getView, animateTo, setInstant, cancelSpring } = useSpringView(
    { x: 0, y: 0, k: 1 },
    { stiffness: VIEW_SPRING_STIFFNESS, damping: VIEW_SPRING_DAMPING, reducedMotion },
  )
  const [gesture, setGesture] = React.useState<Gesture>(null)
  const [linkAt, setLinkAt] = React.useState<Point | null>(null)
  const [selectedEdge, setSelectedEdge] = React.useState<string | null>(null)
  // A dragged node's position stays local to the canvas for the whole gesture —
  // the plan (and its autosave) only hears about it once, on release.
  const [dragPosition, setDragPosition] = React.useState<{ nodeId: string; x: number; y: number } | null>(null)
  // Link-drag hint for the node under the cursor, and the ghost of a pending
  // edge dropped somewhere invalid (fades out instead of being cut).
  const [linkHover, setLinkHover] = React.useState<{ id: string; valid: boolean } | null>(null)
  const [linkFade, setLinkFade] = React.useState<{ d: string } | null>(null)
  const intentRef = React.useRef<CanvasIntent>({ mode: 'fit' })
  const refitFrame = React.useRef(0)
  const pendingRefit = React.useRef(false)
  const panTrail = React.useRef<Array<{ t: number; x: number; y: number }>>([])
  const gestureRef = React.useRef<Gesture>(null)
  gestureRef.current = gesture
  const geometryKey = React.useMemo(
    () => layout.nodes
      .map(node => `${node.id}:${node.x}:${node.y}:${node.width}:${node.height}`)
      .join('|'),
    [layout.nodes],
  )

  // A gesture reads the newest layout/view/callbacks without re-subscribing its
  // window listeners on every pointermove.
  const live = React.useRef({ view, layout, positions, plan, onMoveNode, onConnect })
  live.current = { view, layout, positions, plan, onMoveNode, onConnect }

  const viewport = React.useCallback((): Viewport | null => {
    const rect = svgRef.current?.getBoundingClientRect()
    if (!rect || rect.width <= 0 || rect.height <= 0) return null
    return { width: rect.width, height: rect.height }
  }, [])

  const rememberManualZoom = React.useCallback((next: CanvasView) => {
    const size = viewport()
    if (size) intentRef.current = captureCanvasIntent(next, size)
  }, [viewport])

  const rememberManualPan = React.useCallback((next: CanvasView) => {
    const size = viewport()
    if (!size) return
    const focus = captureCanvasIntent(next, size).focus
    const previous = intentRef.current
    intentRef.current = previous.mode === 'manual'
      ? { mode: 'manual', k: previous.k, focus }
      : { mode: 'manual', k: ZOOM_MAX, focus }
  }, [viewport])

  const applyRefit = React.useCallback(() => {
    const size = viewport()
    const box = live.current.layout
    if (!size || !box.nodes.length || !box.width || !box.height) return
    const next = refitGraphView(size, box, intentRef.current)
    if (!sameView(getView(), next)) animateTo(next)
  }, [viewport, getView, animateTo])

  const scheduleRefit = React.useCallback(() => {
    if (gestureRef.current) {
      pendingRefit.current = true
      return
    }
    if (refitFrame.current) return
    refitFrame.current = requestAnimationFrame(() => {
      refitFrame.current = 0
      if (gestureRef.current) {
        pendingRefit.current = true
        return
      }
      pendingRefit.current = false
      applyRefit()
    })
  }, [applyRefit])

  const toGraphPoint = React.useCallback((event: { clientX: number; clientY: number }): Point => {
    const rect = svgRef.current?.getBoundingClientRect()
    if (!rect) return { x: 0, y: 0 }
    const { view: current } = live.current
    return {
      x: (event.clientX - rect.left - current.x) / current.k,
      y: (event.clientY - rect.top - current.y) / current.k,
    }
  }, [])

  const zoomTo = React.useCallback((nextK: number, focus?: Point) => {
    const current = getView()
    const zoomMin = current.k < ZOOM_MIN ? FIT_ZOOM_MIN : ZOOM_MIN
    const k = Math.min(ZOOM_MAX, Math.max(zoomMin, nextK))
    if (Math.abs(k - current.k) < 0.001) return
    if (intentRef.current.mode === 'fit' && current.k < ZOOM_MIN && k < current.k) return
    const rect = svgRef.current?.getBoundingClientRect()
    const at = focus ?? { x: (rect?.width ?? 0) / 2, y: (rect?.height ?? 0) / 2 }
    // Keep whatever sits under `at` pinned there while the scale changes.
    const next = {
      k,
      x: at.x - (at.x - current.x) * (k / current.k),
      y: at.y - (at.y - current.y) * (k / current.k),
    }
    rememberManualZoom(next)
    animateTo(next)
  }, [rememberManualZoom, getView, animateTo])

  // React attaches wheel listeners passively at the root, so a non-passive native
  // listener is the only way to zoom without the page scrolling underneath.
  React.useEffect(() => {
    const element = svgRef.current
    if (!element) return
    const onWheel = (event: WheelEvent) => {
      event.preventDefault()
      const rect = element.getBoundingClientRect()
      const focus = { x: event.clientX - rect.left, y: event.clientY - rect.top }
      // Line-mode wheels (Firefox) report deltas in lines, not pixels.
      const deltaY = event.deltaMode === WheelEvent.DOM_DELTA_LINE
        ? event.deltaY * WHEEL_LINE_HEIGHT
        : event.deltaY
      setInstant(current => {
        const zoomMin = current.k < ZOOM_MIN ? FIT_ZOOM_MIN : ZOOM_MIN
        const k = Math.min(ZOOM_MAX, Math.max(zoomMin, current.k * Math.exp(-deltaY * ZOOM_WHEEL_SPEED)))
        if (Math.abs(k - current.k) < 0.001) return current
        if (intentRef.current.mode === 'fit' && current.k < ZOOM_MIN && k < current.k) return current
        const next = {
          k,
          x: focus.x - (focus.x - current.x) * (k / current.k),
          y: focus.y - (focus.y - current.y) * (k / current.k),
        }
        rememberManualZoom(next)
        return next
      })
    }
    element.addEventListener('wheel', onWheel, { passive: false })
    return () => element.removeEventListener('wheel', onWheel)
  }, [rememberManualZoom, setInstant])

  // Fit goes through the same coalesced refit path as resizes, and the refit
  // itself springs the camera to the framed view instead of snapping to it.
  const fit = React.useCallback(() => {
    intentRef.current = { mode: 'fit' }
    scheduleRefit()
  }, [scheduleRefit])

  // The canvas viewport changes when Plan Chat, workflow metadata, the inspector,
  // or the browser itself changes size. Observe the actual SVG rather than trying
  // to mirror every parent-panel state here. Resize bursts are coalesced to one
  // transform per animation frame, and graph geometry changes use the same path.
  React.useLayoutEffect(() => {
    const element = svgRef.current
    if (!element) return
    const observer = typeof ResizeObserver === 'undefined'
      ? null
      : new ResizeObserver(scheduleRefit)
    observer?.observe(element)
    window.addEventListener('resize', scheduleRefit)
    scheduleRefit()
    return () => {
      observer?.disconnect()
      window.removeEventListener('resize', scheduleRefit)
      if (refitFrame.current) cancelAnimationFrame(refitFrame.current)
      refitFrame.current = 0
    }
  }, [scheduleRefit])

  React.useLayoutEffect(() => {
    scheduleRefit()
  }, [geometryKey, layout.x, layout.y, layout.width, layout.height, scheduleRefit])

  /** The node under a graph point as a link-drop candidate: valid unless it is
   *  the source itself or a trigger (an entry point can never be an edge's far
   *  end). Drives both the hover hint per frame and the drop on release. */
  const linkTargetAt = React.useCallback((point: Point, from: string): { id: string; valid: boolean } | null => {
    const { layout: currentLayout, plan: currentPlan } = live.current
    const id = hitTestNode(currentLayout, point)
    if (!id) return null
    const targetNode = currentPlan.nodes.find(node => node.id === id)
    return { id, valid: id !== from && !!targetNode && targetNode.type !== 'trigger' }
  }, [])

  /** Pan release: seed the camera spring with the fling velocity measured over
   *  the last few moves (projection ∝ velocity, no fixed duration) and bring
   *  any rubber-band overshoot back inside the bounds. */
  const releasePan = React.useCallback((event: PointerEvent) => {
    const trail = panTrail.current
    panTrail.current = []
    if (!trail.length) return
    const size = viewport()
    const box = live.current.layout
    if (!size || !box.nodes.length) return
    let velocityX = 0
    let velocityY = 0
    const first = trail[0]
    const last = trail[trail.length - 1]
    const span = (last.t - first.t) / 1000
    const idle = (event.timeStamp - last.t) / 1000
    if (span > 0.005 && idle < 0.1) {
      // Guard against two samples landing on the same timestamp: cap the fling.
      const cap = Math.min(1, PAN_FLING_MAX_VELOCITY / (Math.hypot(last.x - first.x, last.y - first.y) / span || 1))
      velocityX = (last.x - first.x) / span * cap
      velocityY = (last.y - first.y) / span * cap
    }
    const current = getView()
    const projected = {
      ...current,
      x: current.x + velocityX * PAN_MOMENTUM_SECONDS,
      y: current.y + velocityY * PAN_MOMENTUM_SECONDS,
    }
    const target = clampViewToBounds(projected, size, box)
    if (sameView(current, target) && !velocityX && !velocityY) return
    rememberManualPan(target)
    animateTo(target, { x: velocityX, y: velocityY, k: 0 })
  }, [viewport, getView, rememberManualPan, animateTo])

  // The ghost pending edge lingers for one fast token duration, then unmounts.
  React.useEffect(() => {
    if (!linkFade) return
    const raw = getComputedStyle(document.documentElement).getPropertyValue('--t-fast').trim()
    const parsed = raw.endsWith('ms') ? Number.parseFloat(raw) : raw.endsWith('s') ? Number.parseFloat(raw) * 1000 : Number.NaN
    const timer = window.setTimeout(() => setLinkFade(null), (Number.isFinite(parsed) ? parsed : 140) + 50)
    return () => window.clearTimeout(timer)
  }, [linkFade])

  // Listening on the window rather than capturing the pointer means a gesture
  // still completes when the pointer is released outside the canvas.
  React.useEffect(() => {
    if (!gesture) return
    const onMove = (event: PointerEvent) => {
      if (gesture.kind === 'pan') {
        panTrail.current.push({ t: event.timeStamp, x: event.clientX, y: event.clientY })
        if (panTrail.current.length > PAN_TRAIL_LENGTH) panTrail.current.shift()
        setInstant(current => {
          const raw = {
            ...current,
            x: gesture.origin.x + (event.clientX - gesture.from.x),
            y: gesture.origin.y + (event.clientY - gesture.from.y),
          }
          const size = viewport()
          const box = live.current.layout
          const next = size && box.nodes.length ? rubberBandView(raw, size, box) : raw
          rememberManualPan(next)
          return next
        })
        return
      }
      const point = toGraphPoint(event)
      if (gesture.kind === 'node-pending') {
        // Sloppy clicks must not move nodes: travel past the hysteresis first,
        // then the node tracks 1:1 from the original grab offset.
        const travelled = Math.hypot(event.clientX - gesture.down.x, event.clientY - gesture.down.y)
        if (travelled < DRAG_HYSTERESIS_PX) return
        setGesture({ kind: 'node', nodeId: gesture.nodeId, grab: gesture.grab })
        setDragPosition({
          nodeId: gesture.nodeId,
          x: Math.round(point.x - gesture.grab.x),
          y: Math.round(point.y - gesture.grab.y),
        })
        return
      }
      if (gesture.kind === 'node') {
        setDragPosition({
          nodeId: gesture.nodeId,
          x: Math.round(point.x - gesture.grab.x),
          y: Math.round(point.y - gesture.grab.y),
        })
        return
      }
      setLinkAt(point)
      setLinkHover(linkTargetAt(point, gesture.from))
    }
    const onUp = (event: PointerEvent) => {
      const endedNodeDrag = gesture.kind === 'node'
      if (gesture.kind === 'pan') {
        releasePan(event)
      }
      if (gesture.kind === 'node') {
        // One commit per drag: the plan (and autosave) only sees the resting spot.
        const point = toGraphPoint(event)
        const base = live.current.positions.get(gesture.nodeId)
        const x = Math.round(point.x - gesture.grab.x)
        const y = Math.round(point.y - gesture.grab.y)
        if (base && (base.x !== x || base.y !== y)) {
          live.current.onMoveNode(gesture.nodeId, x, y)
        }
        setDragPosition(null)
      }
      if (gesture.kind === 'link') {
        const point = toGraphPoint(event)
        const target = linkTargetAt(point, gesture.from)
        if (target?.valid) {
          live.current.onConnect(gesture.from, target.id)
        } else {
          const source = live.current.positions.get(gesture.from)
          if (source) {
            setLinkFade({
              d: edgePath(
                { x: source.x + source.width, y: source.y + source.height / 2 },
                point,
              ),
            })
          }
        }
        setLinkHover(null)
      }
      setGesture(null)
      setLinkAt(null)
      gestureRef.current = null
      if (endedNodeDrag || pendingRefit.current) {
        scheduleRefit()
      }
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onUp)
    return () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      window.removeEventListener('pointercancel', onUp)
    }
  }, [gesture, toGraphPoint, rememberManualPan, scheduleRefit, setInstant, linkTargetAt, releasePan, viewport])

  function beginPan(event: React.PointerEvent<SVGSVGElement>) {
    if (event.button !== 0) return
    setSelectedEdge(null)
    onDeselect()
    // A pointer going down catches the camera mid-flight at its on-screen spot.
    cancelSpring()
    const current = getView()
    panTrail.current = [{ t: event.timeStamp, x: event.clientX, y: event.clientY }]
    setGesture({ kind: 'pan', from: { x: event.clientX, y: event.clientY }, origin: { x: current.x, y: current.y } })
  }

  function beginNodeDrag(event: React.PointerEvent, nodeId: string) {
    if (event.button !== 0) return
    event.stopPropagation()
    onSelect(nodeId)
    if (!editable) return
    cancelSpring()
    const position = positions.get(nodeId)
    if (!position) return
    const point = toGraphPoint(event)
    setGesture({
      kind: 'node-pending',
      nodeId,
      down: { x: event.clientX, y: event.clientY },
      grab: { x: point.x - position.x, y: point.y - position.y },
    })
  }

  function beginLink(event: React.PointerEvent, nodeId: string) {
    if (event.button !== 0 || !editable) return
    event.stopPropagation()
    cancelSpring()
    setLinkAt(toGraphPoint(event))
    setGesture({ kind: 'link', from: nodeId })
  }

  const linking = gesture?.kind === 'link' ? gesture : null
  // Positions as rendered this frame: the dragged node overrides its laid-out
  // spot so it (and its edges) track the pointer without touching the plan.
  const renderPositions = React.useMemo(() => {
    if (!dragPosition) return positions
    const base = positions.get(dragPosition.nodeId)
    if (!base) return positions
    return new Map(positions).set(dragPosition.nodeId, { ...base, x: dragPosition.x, y: dragPosition.y })
  }, [positions, dragPosition])
  const linkSource = linking ? renderPositions.get(linking.from) : undefined

  return <div className="graph-canvas-scroll">
    {/* Adding a node is a canvas act, so it lives on the canvas — reachable
        whether or not a node happens to be selected. */}
    {editable && <div className="graph-canvas-tools">
      <button className="ghost-button" onClick={onAddNode}>+ Node</button>
      <button className="ghost-button" onClick={onAddScript} title="A step that runs a saved script from scripts/ — no AI involved">+ Script</button>
      <button className="ghost-button" onClick={onAddTrigger} disabled={hasTrigger}>+ Trigger</button>
    </div>}
    <div className="graph-zoom-controls">
      <button className="row-action" onClick={() => zoomTo(view.k * 1.25)} aria-label="Zoom in">+</button>
      <button className="row-action" onClick={() => zoomTo(view.k / 1.25)} aria-label="Zoom out">−</button>
      <button className="row-action" onClick={fit} aria-label="Fit graph to view">⤢</button>
    </div>
    <svg
      ref={svgRef}
      className={`graph-canvas${gesture && gesture.kind !== 'node-pending' ? ` grabbing-${gesture.kind}` : ''}`}
      onPointerDown={beginPan}
      aria-label={`${job.title} workflow graph`}
    >
      <defs>
        <marker id="graph-arrow" markerWidth="10" markerHeight="10" refX="9" refY="3" orient="auto" markerUnits="strokeWidth">
          <path className="graph-arrow-head" d="M0,0 L0,6 L9,3 z" />
        </marker>
      </defs>
      <g transform={`translate(${view.x} ${view.y}) scale(${view.k})`}>
        {plan.edges.map(edge => {
          const source = renderPositions.get(edge.from)
          const target = renderPositions.get(edge.to)
          if (!source || !target) return null
          const key = `${edge.from}:${edge.to}`
          const from = { x: source.x + source.width, y: source.y + source.height / 2 }
          const to = { x: target.x, y: target.y + target.height / 2 }
          const selected = selectedEdge === key
          return <g key={key} className={`graph-edge-group${selected ? ' selected' : ''}`}>
            <path className="graph-edge" d={edgePath(from, to)} markerEnd="url(#graph-arrow)" />
            {/* A 2px curve is far too thin to click; this invisible one is the hit area. */}
            <path
              className="graph-edge-hit"
              d={edgePath(from, to)}
              onPointerDown={event => {
                if (!editable) return
                event.stopPropagation()
                setSelectedEdge(current => current === key ? null : key)
              }}
            />
            {selected && editable && <g
              className="graph-edge-delete"
              role="button"
              tabIndex={0}
              aria-label={`Remove connection from ${edge.from} to ${edge.to}`}
              onPointerDown={event => {
                event.stopPropagation()
                setSelectedEdge(null)
                onDisconnect(edge.from, edge.to)
              }}
              onKeyDown={event => {
                if (event.key !== 'Enter' && event.key !== ' ') return
                setSelectedEdge(null)
                onDisconnect(edge.from, edge.to)
              }}
            >
              <circle cx={(from.x + to.x) / 2} cy={(from.y + to.y) / 2} r="9" />
              <text x={(from.x + to.x) / 2} y={(from.y + to.y) / 2 + 4}>×</text>
            </g>}
          </g>
        })}

        {linking && linkSource && linkAt && <path
          className="graph-edge graph-edge-pending"
          d={edgePath(
            { x: linkSource.x + linkSource.width, y: linkSource.y + linkSource.height / 2 },
            linkAt,
          )}
        />}

        {/* An invalid drop fades the pending edge out over --t-fast instead of
            cutting it (opacity/transition reference tokens, not literals). */}
        {linkFade && <path
          className="graph-edge graph-edge-pending"
          d={linkFade.d}
          style={{ opacity: 0, transition: 'opacity var(--t-fast) var(--ease)' }}
        />}

        {layout.nodes.map(position => {
          const definition = plan.nodes.find(node => node.id === position.id)
          if (!definition) return null
          const state = stateFor(job, definition.id)
          const status = state?.status ?? 'pending'
          const trigger = definition.type === 'trigger'
          const script = definition.type === 'script'
          const agent = definition.profile_id
            ? profiles.find(profile => profile.id === definition.profile_id)
            : undefined
          // The job's work binding rides on the card: where it runs (target) is
          // as load-bearing as what it emits (output kind).
          const binding = definition.target_ambiguous
            ? ' · where?'
            : definition.target
              ? ` · ${definition.target === 'ops' ? 'ops' : definition.target === '.' ? 'repo' : `repo ${definition.target}`}`
              : ''
          // A script card leads with what it runs — the command is its identity
          // the way the instruction is an agent node's.
          const subtitle = trigger
            ? (definition.schedule ? 'manual intake · schedule seed' : 'manual intake')
            : script
              ? `⚡ scripts/${definition.command ?? ''}`
              : `${definition.output_kind}${binding}${agent ? ` · ${agent.name}` : ''}`
          const scriptResult = script ? lastOutputLine(state?.output) : null
          const placed = renderPositions.get(definition.id) ?? position
          const grabbing = dragPosition?.nodeId === definition.id
          const linkHint = linkHover?.id === definition.id
            ? (linkHover.valid ? ' link-target' : ' link-invalid')
            : ''
          return <g
            key={definition.id}
            className={`graph-node st-${status}${definition.id === selectedId ? ' selected' : ''}${trigger ? ' is-trigger' : ''}${script ? ' is-script' : ''}${editable ? ' draggable' : ''}${grabbing ? ' grabbing' : ''}${linkHint}`}
            /* While grabbed, the .grabbing press-scale owns the CSS transform, so
               the position rides on the (separate, composable) translate property;
               otherwise the transform attribute lets programmatic moves tween. */
            transform={grabbing ? undefined : `translate(${placed.x} ${placed.y})`}
            style={grabbing ? { translate: `${placed.x}px ${placed.y}px` } : undefined}
            role="button"
            tabIndex={0}
            aria-label={`${definition.name}, ${statusLabel(status)}`}
            onPointerDown={event => beginNodeDrag(event, definition.id)}
            onKeyDown={event => {
              if (event.key === 'Enter' || event.key === ' ') onSelect(definition.id)
            }}
          >
            <rect width={position.width} height={position.height} rx="12" />
            <circle className="graph-node-dot" cx="22" cy="24" r="6" />
            <text className="graph-node-name" x="38" y="29">
              {definition.name.length > 24 ? `${definition.name.slice(0, 23)}…` : definition.name}
            </text>
            <text className="graph-node-kind" x="22" y="55">{subtitle}</text>
            <text className="graph-node-status" x="22" y="76">
              {statusLabel(status)}{definition.review_required ? ' · review gate' : ''}
              {scriptResult ? ` · ${scriptResult.length > 26 ? `${scriptResult.slice(0, 25)}…` : scriptResult}` : ''}
            </text>
            {editable && !trigger && <circle
              className="graph-handle graph-handle-in"
              cx="0"
              cy={position.height / 2}
              r={HANDLE_RADIUS}
            />}
            {editable && <circle
              className="graph-handle graph-handle-out"
              cx={position.width}
              cy={position.height / 2}
              r={HANDLE_RADIUS}
              onPointerDown={event => beginLink(event, definition.id)}
            />}
          </g>
        })}
      </g>
    </svg>
  </div>
}
