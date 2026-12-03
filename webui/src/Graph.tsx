import { Component } from 'preact'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'preact/hooks'
import type { GNode, NodeDetail } from './api'
import { layout, type Layout } from './layout'
import { STATUS, fmtValue } from './util'
import { Value } from './Value'

const NODE_H = 44
/** Above this many nodes only what's near the screen is drawn. */
const CULL_MIN = 300
/** Below this zoom text is unreadable anyway: nodes and edges are drawn as a few combined paths,
 *  one per look (status, selected, faded), so thousands on screen still pan smoothly. */
const LOW_ZOOM = 0.45

interface Props {
  nodes: GNode[]
  labels: Map<string, string>
  selected: string | null
  dim: Set<string> | null
  related: Set<string> | null
  dir: 'LR' | 'TB'
  root?: string
  highlight?: Set<string> | null              // lit up from elsewhere (a job's results, say)
  focus?: { ids: string[]; n: number } | null // bring these into view (a new n each time)
  fitKey: string
  canHover: boolean
  onSelect: (id: string | null) => void
  onDetails: (id: string) => void
  onToggleDir: () => void
  detail: (id: string) => Promise<NodeDetail>
  empty: preact.ComponentChildren
  tools?: preact.ComponentChildren
}

interface View { k: number; x: number; y: number }
/** The part of the graph (in layout coordinates) that's drawn, and how. */
interface Win { x0: number; y0: number; x1: number; y1: number; low: boolean; cull: boolean }

function nodeWidth(n: GNode, label: string): number {
  return Math.min(Math.max(Math.max(n.kind.length * 7.7, label.length * 6.5) + 34, 104), 260)
}

function clip(s: string, w: number, px: number): string {
  const max = Math.floor((w - 28) / px)
  return s.length > max ? `${s.slice(0, Math.max(1, max - 1))}…` : s
}

/** Recent layouts by graph structure, so clearing a filter brings the full graph back at once. */
const layouts = new Map<string, Layout>()

const transform = (v: View) => `translate(${v.x},${v.y}) scale(${v.k})`

export function GraphPane(p: Props) {
  const wrap = useRef<HTMLDivElement>(null)
  const layer = useRef<SVGGElement>(null)
  // The view lives in a ref and goes straight to the layer's transform attribute: panning and
  // zooming don't re-render. A re-render is scheduled (once per frame) only when something drawn
  // from the view has to follow: the popover, or the window of drawn nodes.
  const view = useRef<View>({ k: 1, x: 0, y: 0 })
  const [, setTick] = useState(0)
  const [hover, setHover] = useState<string | null>(null)
  const [info, setInfo] = useState<NodeDetail | null>(null)
  const [win, setWin] = useState<Win | null>(null)

  const key = useMemo(() => `${p.dir}|${p.nodes.map((n) => `${n.id}:${n.deps.join(',')}:${p.labels.get(n.id)?.length}`).join(';')}`,
    [p.nodes, p.labels, p.dir])
  const lay = useMemo<Layout>(() => {
    let l = layouts.get(key)
    if (l) layouts.delete(key)   // re-inserted below as the most recent
    else l = layout(p.nodes.map((n) => ({ id: n.id, deps: n.deps, w: nodeWidth(n, p.labels.get(n.id) ?? ''), h: NODE_H })), p.dir)
    layouts.set(key, l)
    if (layouts.size > 6) layouts.delete(layouts.keys().next().value!)
    return l
  }, [key])
  const cull = p.nodes.length > CULL_MIN

  // the drawn window: the viewport plus most of a screen around it, recomputed when the viewport
  // leaves it, when zooming in makes it much bigger than needed, or when the level of detail changes
  const winRef = useRef(win)
  winRef.current = win
  const updateWin = useCallback((force = false) => {
    const el = wrap.current
    if (!el) return
    const v = view.current
    const low = v.k < LOW_ZOOM
    if (!cull) {
      if (force || winRef.current?.low !== low || winRef.current.cull) setWin({ x0: -Infinity, y0: -Infinity, x1: Infinity, y1: Infinity, low, cull })
      return
    }
    const W = el.clientWidth / v.k, H = el.clientHeight / v.k
    const x0 = -v.x / v.k, y0 = -v.y / v.k
    const w = winRef.current
    const inside = w && w.cull && w.low === low && x0 >= w.x0 && y0 >= w.y0 && x0 + W <= w.x1 && y0 + H <= w.y1 &&
      (w.x1 - w.x0) * (w.y1 - w.y0) < 12 * W * H
    if (inside && !force) return
    const mx = W * 0.3, my = H * 0.3
    setWin({ x0: x0 - mx, y0: y0 - my, x1: x0 + W + mx, y1: y0 + H + my, low, cull })
  }, [cull])

  const frame = useRef(0)
  const shownRef = useRef<string | null>(null)
  const applyView = useCallback((v: View) => {
    view.current = v
    layer.current?.setAttribute('transform', transform(v))
    if (!frame.current) {
      frame.current = requestAnimationFrame(() => {
        frame.current = 0
        updateWin()
        if (shownRef.current) setTick((t) => t + 1)
      })
    }
  }, [updateWin])
  useEffect(() => () => cancelAnimationFrame(frame.current), [])
  useLayoutEffect(() => updateWin(true), [lay, updateWin])

  const fit = () => {
    const el = wrap.current
    if (!el || !(lay.w > 0 && lay.h > 0 && isFinite(lay.w + lay.h))) return
    const W = el.clientWidth, H = el.clientHeight - 104   // clear of the toolbar and the command line
    let k = Math.min(W / lay.w, H / lay.h, 1.25)
    if (k < 0.6) {   // too small to read: start readable at the top left, pan for the rest
      k = 0.85
      // the top of what's in the first screen's width (the layout's own corner can be empty)
      let x0 = Infinity, y0 = Infinity
      for (const b of lay.boxes.values()) x0 = Math.min(x0, b.x)
      for (const b of lay.boxes.values()) if (b.x < x0 + W / k) y0 = Math.min(y0, b.y)
      return applyView({ k, x: lay.w * k > W ? 28 - x0 * k : (W - lay.w * k) / 2, y: 64 - y0 * k })
    }
    applyView({ k, x: (W - lay.w * k) / 2, y: 44 + Math.max(0, (H - lay.h * k) / 2) })
  }
  useLayoutEffect(fit, [p.fitKey, lay.w, lay.h])

  useEffect(() => {
    const el = wrap.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      if ((e.target as Element).closest('.popover')) return   // let a long popover scroll
      e.preventDefault()
      stopGlide()
      const r = el.getBoundingClientRect()
      zoomAt(Math.exp(-e.deltaY * 0.0016), e.clientX - r.left, e.clientY - r.top)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    const ro = new ResizeObserver(() => updateWin())
    ro.observe(el)
    return () => { el.removeEventListener('wheel', onWheel); ro.disconnect() }
  }, [updateWin])

  const zoomAt = (f: number, cx: number, cy: number) => {
    const v = view.current
    const k = Math.min(3, Math.max(0.05, v.k * f))
    applyView({ k, x: cx - ((cx - v.x) / v.k) * k, y: cy - ((cy - v.y) / v.k) * k })
  }

  // bring `focus` into view: centered, at a readable zoom if it fits, else zoomed out to fit;
  // a short glide (none with reduced motion), and no move at all if it's already in view
  const glide = useRef(0)
  const stopGlide = () => { cancelAnimationFrame(glide.current); glide.current = 0 }
  useEffect(() => {
    const el = wrap.current
    const bs = (p.focus?.ids ?? []).map((id) => lay.boxes.get(id)).filter((b): b is NonNullable<typeof b> => !!b)
    if (!el || !bs.length) return
    const x0 = Math.min(...bs.map((b) => b.x)), y0 = Math.min(...bs.map((b) => b.y))
    const x1 = Math.max(...bs.map((b) => b.x + b.w)), y1 = Math.max(...bs.map((b) => b.y + b.h))
    const top = 56, bottom = 76, side = 24   // clear of the toolbar and the command line
    const aw = el.clientWidth - 2 * side, ah = el.clientHeight - top - bottom
    const v = view.current
    const seen = (k: number, x: number, y: number) => x0 * k + x >= side && x1 * k + x <= side + aw && y0 * k + y >= top && y1 * k + y <= top + ah
    if (v.k >= 0.6 && seen(v.k, v.x, v.y)) return
    let k = Math.min(Math.max(v.k, 0.85), 1.25)
    if ((x1 - x0) * k > aw || (y1 - y0) * k > ah) k = Math.max(0.05, Math.min(aw / (x1 - x0), ah / (y1 - y0)))
    const to = { k, x: side + aw / 2 - ((x0 + x1) / 2) * k, y: top + ah / 2 - ((y0 + y1) / 2) * k }
    stopGlide()
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return applyView(to)
    const from = { ...v }, t0 = performance.now()
    const step = (t: number) => {
      const a = Math.min(1, (t - t0) / 320), e = 1 - (1 - a) ** 3
      applyView({ k: from.k + (to.k - from.k) * e, x: from.x + (to.x - from.x) * e, y: from.y + (to.y - from.y) * e })
      glide.current = a < 1 ? requestAnimationFrame(step) : 0
    }
    glide.current = requestAnimationFrame(step)
    return stopGlide
  }, [p.focus?.n, lay])

  // pan with one pointer, pinch-zoom with two; a press that doesn't move is a click
  const pointers = useRef(new Map<number, { x: number; y: number }>())
  const gesture = useRef<{ x0: number; y0: number; vx: number; vy: number; moved: boolean; id: string | null;
    d0?: number; k0?: number; wx?: number; wy?: number } | null>(null)
  const local = (e: PointerEvent) => {
    const r = wrap.current!.getBoundingClientRect()
    return { x: e.clientX - r.left, y: e.clientY - r.top }
  }
  const onDown = (e: PointerEvent) => {
    if ((e.target as Element).closest('.overlay')) return
    stopGlide()
    wrap.current!.setPointerCapture(e.pointerId)
    pointers.current.set(e.pointerId, local(e))
    const v = view.current
    if (pointers.current.size === 1) {
      const id = (e.target as Element).closest('[data-id]')?.getAttribute('data-id') ?? (winRef.current?.low ? hit(local(e)) : null)
      gesture.current = { x0: e.clientX, y0: e.clientY, vx: v.x, vy: v.y, moved: false, id }
    } else if (pointers.current.size === 2 && gesture.current) {
      const [a, b] = [...pointers.current.values()]
      const cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2
      Object.assign(gesture.current, { moved: true, d0: Math.hypot(a.x - b.x, a.y - b.y), k0: v.k,
        wx: (cx - v.x) / v.k, wy: (cy - v.y) / v.k })
    }
  }
  // zoomed out, nodes have no elements of their own: find the one under the pointer in the layout
  const layRef = useRef(lay)
  layRef.current = lay
  const hit = (pt: { x: number; y: number }): string | null => {
    const v = view.current
    const x = (pt.x - v.x) / v.k, y = (pt.y - v.y) / v.k
    for (const [id, b] of layRef.current.boxes) if (x >= b.x && x <= b.x + b.w && y >= b.y && y <= b.y + b.h) return id
    return null
  }
  const onMove = (e: PointerEvent) => {
    const g = gesture.current
    if (!g || !pointers.current.has(e.pointerId)) return
    pointers.current.set(e.pointerId, local(e))
    if (pointers.current.size === 2 && g.d0) {
      const [a, b] = [...pointers.current.values()]
      const k = Math.min(3, Math.max(0.05, g.k0! * Math.hypot(a.x - b.x, a.y - b.y) / g.d0))
      const cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2
      applyView({ k, x: cx - g.wx! * k, y: cy - g.wy! * k })
      return
    }
    const dx = e.clientX - g.x0, dy = e.clientY - g.y0
    if (!g.moved && Math.hypot(dx, dy) > 4) g.moved = true
    if (g.moved) applyView({ ...view.current, x: g.vx + dx, y: g.vy + dy })
  }
  const onUp = (e: PointerEvent) => {
    pointers.current.delete(e.pointerId)
    const g = gesture.current
    if (pointers.current.size === 0) {
      if (g && !g.moved) p.onSelect(g.id)
      gesture.current = null
    }
  }
  // hover, delegated: one listener instead of two per node; ignored while panning. A node and
  // its popover hover as one: leaving the node starts a short grace period, so the pointer can
  // cross the gap to the popover (and click its links) without it closing.
  const leave = useRef(0)
  const stay = () => { clearTimeout(leave.current); leave.current = 0 }
  useEffect(() => stay, [])
  const onOver = (e: PointerEvent) => {
    if (!p.canHover || gesture.current?.moved) return
    const t = e.target as Element
    if (t.closest('.popover')) return stay()
    const id = t.closest('[data-id]')?.getAttribute('data-id') ?? null
    if (id) {
      stay()
      if (id !== hover) setHover(id)
    } else if (hover && !leave.current) {
      leave.current = window.setTimeout(() => { leave.current = 0; setHover(null) }, 300)
    }
  }

  // popover: hovered node (mouse), or the selected one on touch screens
  const shown = p.canHover ? hover : p.selected
  shownRef.current = shown
  useEffect(() => {
    setInfo(null)
    if (!shown) return
    let live = true
    const t = setTimeout(() => p.detail(shown).then((d) => live && setInfo(d)).catch(() => {}), p.canHover ? 180 : 0)
    return () => { live = false; clearTimeout(t) }
  }, [shown])

  const byId = useMemo(() => new Map(p.nodes.map((n) => [n.id, n])), [p.nodes])
  const pop = shown ? byId.get(shown) : undefined
  const box = shown ? lay.boxes.get(shown) : undefined
  const v = view.current

  return (
    <div class="graph" ref={wrap} onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp}
      onPointerCancel={onUp} onPointerOver={onOver} onPointerLeave={() => { if (p.canHover) { stay(); setHover(null) } }} data-testid="graph">
      <svg class="canvas" role="img" aria-label="Artifact graph">
        <defs>
          {['edge', 'edge-hot'].map((c) => (
            <marker id={`arrow-${c}`} viewBox="0 0 8 8" refX="7.5" refY="4" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0,0.5 L8,4 L0,7.5 z" class={`arrowhead ${c}`} />
            </marker>
          ))}
        </defs>
        <g ref={layer} transform={transform(v)}>
          {/* a window computed for the other mode (before the nodes arrived, say) would draw them all */}
          {win && win.cull === cull && <Layer lay={lay} nodes={p.nodes} labels={p.labels} selected={p.selected} dim={p.dim}
            related={p.related} hl={p.highlight ?? null} win={win} />}
        </g>
      </svg>
      {p.nodes.length === 0 && <div class="empty">{p.empty}</div>}
      <div class="overlay toolbar" role="toolbar" aria-label="Graph view">
        <button title="Fit to view" onClick={fit}>Fit</button>
        <button class="zoom" title="Zoom out" aria-label="Zoom out" onClick={() => zoomAt(1 / 1.25, wrap.current!.clientWidth / 2, wrap.current!.clientHeight / 2)}>−</button>
        <button class="zoom" title="Zoom in" aria-label="Zoom in" onClick={() => zoomAt(1.25, wrap.current!.clientWidth / 2, wrap.current!.clientHeight / 2)}>+</button>
        <button title={p.dir === 'LR' ? 'Lay out top to bottom' : 'Lay out left to right'} onClick={p.onToggleDir}>{p.dir === 'LR' ? '→' : '↓'}</button>
        {p.tools}
      </div>
      {pop && box && (
        <Popover node={pop} info={info?.id === pop.id ? info : null} label={p.labels.get(pop.id) ?? ''} root={p.root}
          x={(box.x + box.w) * v.k + v.x} y={box.y * v.k + v.y} left={box.x * v.k + v.x} bottom={(box.y + box.h) * v.k + v.y}
          wrapW={wrap.current?.clientWidth ?? 0} wrapH={wrap.current?.clientHeight ?? 0} touch={!p.canHover}
          onDetails={() => p.onDetails(pop.id)} />
      )}
    </div>
  )
}

interface LayerProps {
  lay: Layout
  nodes: GNode[]
  labels: Map<string, string>
  selected: string | null
  dim: Set<string> | null
  related: Set<string> | null
  hl: Set<string> | null
  win: Win
}

/** The nodes and edges inside the window. Re-renders only when one of its props changes, so a
 *  hover or a popover update doesn't touch thousands of elements. */
class Layer extends Component<LayerProps> {
  shouldComponentUpdate(next: LayerProps) {
    const cur = this.props as LayerProps
    return (Object.keys(next) as (keyof LayerProps)[]).some((k) => next[k] !== cur[k])
  }

  render(p: LayerProps) {
    const { win, lay } = p
    if (win.low) return this.renderLow(p)
    const out: preact.ComponentChildren[] = []
    for (const e of lay.edges) {
      if (e.x1 < win.x0 || e.x0 > win.x1 || e.y1 < win.y0 || e.y0 > win.y1) continue
      const hot = !!p.related && p.related.has(e.from) && p.related.has(e.to)
      const faded = (p.related && !hot) || (p.dim && (p.dim.has(e.from) || p.dim.has(e.to)))
      const c = hot ? 'edge-hot' : 'edge'
      out.push(<path key={`${e.from}>${e.to}`} d={e.d} class={`${c}${faded ? ' faded' : ''}`} marker-end={`url(#arrow-${c})`} />)
    }
    for (const n of p.nodes) {
      const b = lay.boxes.get(n.id)
      if (!b || b.x + b.w < win.x0 || b.x > win.x1 || b.y + b.h < win.y0 || b.y > win.y1) continue
      const s = STATUS[n.status]
      const label = p.labels.get(n.id) ?? ''
      const faded = (p.dim?.has(n.id) ?? false) || (!!p.related && !p.related.has(n.id))
      out.push(
        <g key={n.id} data-id={n.id} transform={`translate(${b.x},${b.y})`}
          class={`node t-${s.tone}${s.open ? ' open' : ''}${n.status === 'running' ? ' running' : ''}${n.id === p.selected ? ' sel' : ''}${faded ? ' faded' : ''}${p.hl?.has(n.id) ? ' hl' : ''}`}>
          {p.hl?.has(n.id) && <rect class="halo" x="-5" y="-5" width={b.w + 10} height={b.h + 10} rx="11" />}
          <rect class="body" width={b.w} height={b.h} rx="7" />
          <rect class="stripe" width="5" height={b.h - 2} x="1" y="1" rx="3" />
          <title>{`${n.kind} · ${n.status}${label ? ` · ${label}` : ''}`}</title>
          <text class="kind" x="14" y={label ? 18 : 27}>{clip(n.kind, b.w, 7.7)}</text>
          {label && <text class="plabel" x="14" y="34">{clip(label, b.w, 6.5)}</text>}
          <circle class="dot" cx={b.w - 11} cy="11" r="3.5" />
        </g>,
      )
    }
    return <>{out}</>
  }

  /** Zoomed out: one path per look, edges below nodes. */
  renderLow(p: LayerProps) {
    const { win, lay } = p
    const paths = new Map<string, string[]>()
    const add = (cls: string, d: string) => { const a = paths.get(cls); a ? a.push(d) : paths.set(cls, [d]) }
    for (const e of lay.edges) {
      if (e.x1 < win.x0 || e.x0 > win.x1 || e.y1 < win.y0 || e.y0 > win.y1) continue
      const hot = !!p.related && p.related.has(e.from) && p.related.has(e.to)
      const faded = (p.related && !hot) || (p.dim && (p.dim.has(e.from) || p.dim.has(e.to)))
      add(`lod-edge${hot ? ' hot' : ''}${faded ? ' faded' : ''}`, e.d)
    }
    for (const n of p.nodes) {
      const b = lay.boxes.get(n.id)
      if (!b || b.x + b.w < win.x0 || b.x > win.x1 || b.y + b.h < win.y0 || b.y > win.y1) continue
      const s = STATUS[n.status]
      const faded = (p.dim?.has(n.id) ?? false) || (!!p.related && !p.related.has(n.id))
      add(`lod-node t-${s.tone}${s.open ? ' open' : ''}${n.id === p.selected ? ' sel' : ''}${faded ? ' faded' : ''}${p.hl?.has(n.id) ? ' hl' : ''}`,
        `M${b.x},${b.y}h${b.w}v${b.h}h${-b.w}z`)
    }
    return <>{[...paths].map(([cls, d]) => <path key={cls} class={cls} d={d.join('')} />)}</>
  }
}

function Popover(p: { node: GNode; info: NodeDetail | null; label: string; root?: string; x: number; y: number; left: number;
  bottom: number; wrapW: number; wrapH: number; touch: boolean; onDetails: () => void }) {
  const n = p.node
  const s = STATUS[n.status]
  const width = Math.min(300, p.wrapW - 24)
  // beside the node, top below the toolbar; on a narrow touch screen, where beside would cover
  // the node, below it (or above, if there's no room below, clear of the command line)
  const right = p.x + 10 + width < p.wrapW
  const besideLeft = p.left - width - 10 >= 12
  let style: Record<string, string>
  if (p.touch && !right && !besideLeft) {
    const left = `${Math.max(12, Math.min(p.left, p.wrapW - width - 12))}px`
    const top = Math.max(52, p.bottom + 8)
    style = p.wrapH - p.bottom > 260 || p.y < p.wrapH / 2
      ? { left, top: `${top}px`, maxHeight: `${Math.max(160, p.wrapH - top - 84)}px` }
      : { left, bottom: `${Math.max(80, p.wrapH - p.y + 8)}px`, maxHeight: `${Math.max(160, p.y - 60)}px` }
  } else {
    style = { left: right ? `${p.x + 10}px` : `${Math.max(12, Math.min(p.left - width - 10, p.wrapW - width - 12))}px`,
      top: `${Math.max(52, p.y)}px` }
  }
  const fields = p.info?.fields ? Object.entries(p.info.fields) : []
  return (
    <div class={`overlay popover${p.touch ? ' pinned' : ''}`} style={{ ...style, width: `${width}px` }}
      role="dialog" aria-label={`${n.kind} details`}>
      <div class="pop-head">
        <strong>{n.kind}</strong>
        <span class={`badge t-${s.tone}`}>{n.status}</span>
      </div>
      <p class="hint">{n.reason || s.hint}</p>
      <dl class="kv">
        {Object.entries(n.point).map(([k, v]) => [<dt>{k}</dt>, <dd>{fmtValue(v)}</dd>])}
        {Object.keys(n.point).length === 0 && [<dt>point</dt>, <dd>defaults</dd>]}
      </dl>
      {fields.length > 0 && (
        <>
          <div class="sub">fields</div>
          <dl class="kv">{fields.slice(0, 8).map(([k, v]) => [<dt>{k}</dt>, <dd><Value v={v} paths={p.info?.paths} root={p.root} max={6} /></dd>])}</dl>
        </>
      )}
      {p.info?.infeasible && <p class="hint">infeasible: {p.info.infeasible}</p>}
      <div class="pop-foot">
        <code>{n.id.slice(0, 12)}</code>
        {p.touch && <button class="link" onClick={p.onDetails}>Details</button>}
      </div>
    </div>
  )
}
