import { Graph as DGraph, layout as dagreLayout } from '@dagrejs/dagre'
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'preact/hooks'
import type { GNode, NodeDetail } from './api'
import { STATUS, fmtValue } from './util'

const NODE_H = 44

interface Props {
  nodes: GNode[]
  labels: Map<string, string>
  selected: string | null
  dim: Set<string> | null
  related: Set<string> | null
  dir: 'LR' | 'TB'
  fitKey: string
  canHover: boolean
  onSelect: (id: string | null) => void
  onDetails: (id: string) => void
  onToggleDir: () => void
  detail: (id: string) => Promise<NodeDetail>
  empty: preact.ComponentChildren
  tools?: preact.ComponentChildren
}

interface Box { x: number; y: number; w: number; h: number }

function nodeWidth(n: GNode, label: string): number {
  return Math.min(Math.max(Math.max(n.kind.length * 7.7, label.length * 6.5) + 34, 104), 260)
}

function edgePath(pts: { x: number; y: number }[]): string {
  if (pts.length < 2) return ''
  let d = `M${pts[0].x},${pts[0].y}`
  for (let i = 1; i < pts.length - 1; i++) {
    const mx = (pts[i].x + pts[i + 1].x) / 2
    const my = (pts[i].y + pts[i + 1].y) / 2
    d += ` Q${pts[i].x},${pts[i].y} ${i === pts.length - 2 ? `${pts[i + 1].x},${pts[i + 1].y}` : `${mx},${my}`}`
  }
  return pts.length === 2 ? `${d} L${pts[1].x},${pts[1].y}` : d
}

function clip(s: string, w: number, px: number): string {
  const max = Math.floor((w - 28) / px)
  return s.length > max ? `${s.slice(0, Math.max(1, max - 1))}…` : s
}

export function GraphPane(p: Props) {
  const wrap = useRef<HTMLDivElement>(null)
  const [view, setView] = useState({ k: 1, x: 0, y: 0 })
  const [hover, setHover] = useState<string | null>(null)
  const [info, setInfo] = useState<NodeDetail | null>(null)
  const viewRef = useRef(view)
  viewRef.current = view

  const key = `${p.dir}|${p.nodes.map((n) => `${n.id}:${n.deps.join(',')}:${p.labels.get(n.id)?.length}`).join(';')}`
  const lay = useMemo(() => {
    const g = new DGraph()
    g.setGraph({ rankdir: p.dir, nodesep: 14, ranksep: p.dir === 'LR' ? 54 : 40, marginx: 24, marginy: 24 })
    g.setDefaultEdgeLabel(() => ({}))
    const ids = new Set(p.nodes.map((n) => n.id))
    for (const n of p.nodes) g.setNode(n.id, { width: nodeWidth(n, p.labels.get(n.id) ?? ''), height: NODE_H })
    for (const n of p.nodes) for (const d of n.deps) if (ids.has(d)) g.setEdge(d, n.id)
    dagreLayout(g)
    const boxes = new Map<string, Box>()
    for (const id of g.nodes()) {
      const v = g.node(id)
      boxes.set(id, { x: v.x - v.width / 2, y: v.y - v.height / 2, w: v.width, h: v.height })
    }
    const edges = g.edges().map((e) => ({ from: e.v, to: e.w, d: edgePath(g.edge(e).points ?? []) }))
    const gr = g.graph()
    return { boxes, edges, w: gr.width ?? 0, h: gr.height ?? 0 }
  }, [key])

  const fit = () => {
    const el = wrap.current
    if (!el || !(lay.w > 0 && lay.h > 0 && isFinite(lay.w + lay.h))) return
    const W = el.clientWidth, H = el.clientHeight - 104   // clear of the toolbar and the command line
    let k = Math.min(W / lay.w, H / lay.h, 1.25)
    if (k < 0.6) {   // too small to read: start readable at the top left and pan for the rest
      k = 0.85
      return setView({ k, x: lay.w * k > W ? 4 : (W - lay.w * k) / 2, y: 44 })
    }
    setView({ k, x: (W - lay.w * k) / 2, y: 44 + Math.max(0, (H - lay.h * k) / 2) })
  }
  useLayoutEffect(fit, [p.fitKey, lay.w, lay.h])

  useEffect(() => {
    const el = wrap.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      const r = el.getBoundingClientRect()
      zoomAt(Math.exp(-e.deltaY * 0.0016), e.clientX - r.left, e.clientY - r.top)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  const zoomAt = (f: number, cx: number, cy: number) => {
    const v = viewRef.current
    const k = Math.min(3, Math.max(0.12, v.k * f))
    setView({ k, x: cx - ((cx - v.x) / v.k) * k, y: cy - ((cy - v.y) / v.k) * k })
  }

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
    wrap.current!.setPointerCapture(e.pointerId)
    pointers.current.set(e.pointerId, local(e))
    const v = viewRef.current
    if (pointers.current.size === 1) {
      const id = (e.target as Element).closest('[data-id]')?.getAttribute('data-id') ?? null
      gesture.current = { x0: e.clientX, y0: e.clientY, vx: v.x, vy: v.y, moved: false, id }
    } else if (pointers.current.size === 2 && gesture.current) {
      const [a, b] = [...pointers.current.values()]
      const cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2
      Object.assign(gesture.current, { moved: true, d0: Math.hypot(a.x - b.x, a.y - b.y), k0: v.k,
        wx: (cx - v.x) / v.k, wy: (cy - v.y) / v.k })
    }
  }
  const onMove = (e: PointerEvent) => {
    const g = gesture.current
    if (!g || !pointers.current.has(e.pointerId)) return
    pointers.current.set(e.pointerId, local(e))
    if (pointers.current.size === 2 && g.d0) {
      const [a, b] = [...pointers.current.values()]
      const k = Math.min(3, Math.max(0.12, g.k0! * Math.hypot(a.x - b.x, a.y - b.y) / g.d0))
      const cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2
      setView({ k, x: cx - g.wx! * k, y: cy - g.wy! * k })
      return
    }
    const dx = e.clientX - g.x0, dy = e.clientY - g.y0
    if (!g.moved && Math.hypot(dx, dy) > 4) g.moved = true
    if (g.moved) setView((v) => ({ ...v, x: g.vx + dx, y: g.vy + dy }))
  }
  const onUp = (e: PointerEvent) => {
    pointers.current.delete(e.pointerId)
    const g = gesture.current
    if (pointers.current.size === 0) {
      if (g && !g.moved) p.onSelect(g.id)
      gesture.current = null
    }
  }

  // popover: hovered node (mouse), or the selected one on touch screens
  const shown = p.canHover ? hover : p.selected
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

  return (
    <div class="graph" ref={wrap} onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp}
      onPointerCancel={onUp} data-testid="graph">
      <svg class="canvas" role="img" aria-label="Artifact graph">
        <defs>
          {['edge', 'edge-hot'].map((c) => (
            <marker id={`arrow-${c}`} viewBox="0 0 8 8" refX="7.5" refY="4" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0,0.5 L8,4 L0,7.5 z" class={`arrowhead ${c}`} />
            </marker>
          ))}
        </defs>
        <g transform={`translate(${view.x},${view.y}) scale(${view.k})`}>
          {lay.edges.map((e) => {
            const hot = !!p.related && p.related.has(e.from) && p.related.has(e.to)
            const faded = (p.related && !hot) || (p.dim && (p.dim.has(e.from) || p.dim.has(e.to)))
            const c = hot ? 'edge-hot' : 'edge'
            return <path key={`${e.from}>${e.to}`} d={e.d} class={`${c}${faded ? ' faded' : ''}`} marker-end={`url(#arrow-${c})`} />
          })}
          {p.nodes.map((n) => {
            const b = lay.boxes.get(n.id)
            if (!b) return null
            const s = STATUS[n.status]
            const label = p.labels.get(n.id) ?? ''
            const faded = (p.dim?.has(n.id) ?? false) || (!!p.related && !p.related.has(n.id))
            return (
              <g key={n.id} data-id={n.id} transform={`translate(${b.x},${b.y})`}
                class={`node t-${s.tone}${s.open ? ' open' : ''}${n.status === 'running' ? ' running' : ''}${n.id === p.selected ? ' sel' : ''}${faded ? ' faded' : ''}`}
                onPointerEnter={() => p.canHover && setHover(n.id)} onPointerLeave={() => p.canHover && setHover(null)}>
                <title>{`${n.kind} · ${n.status}${label ? ` · ${label}` : ''}`}</title>
                <rect class="body" width={b.w} height={b.h} rx="7" />
                <rect class="stripe" width="5" height={b.h - 2} x="1" y="1" rx="3" />
                <text class="kind" x="14" y={label ? 18 : 27}>{clip(n.kind, b.w, 7.7)}</text>
                {label && <text class="plabel" x="14" y="34">{clip(label, b.w, 6.5)}</text>}
                <circle class="dot" cx={b.w - 11} cy="11" r="3.5" />
              </g>
            )
          })}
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
        <Popover node={pop} info={info?.id === pop.id ? info : null} label={p.labels.get(pop.id) ?? ''}
          x={(box.x + box.w) * view.k + view.x} y={box.y * view.k + view.y} left={box.x * view.k + view.x}
          wrapW={wrap.current?.clientWidth ?? 0} touch={!p.canHover}
          onDetails={() => p.onDetails(pop.id)} />
      )}
    </div>
  )
}

function Popover(p: { node: GNode; info: NodeDetail | null; label: string; x: number; y: number; left: number;
  wrapW: number; touch: boolean; onDetails: () => void }) {
  const n = p.node
  const s = STATUS[n.status]
  const width = Math.min(300, p.wrapW - 24)
  const right = p.x + 10 + width < p.wrapW
  const style = right ? { left: `${p.x + 10}px` } : { left: `${Math.max(12, Math.min(p.left - width - 10, p.wrapW - width - 12))}px` }
  const fields = p.info?.fields ? Object.entries(p.info.fields) : []
  return (
    <div class={`overlay popover${p.touch ? ' pinned' : ''}`} style={{ ...style, top: `${Math.max(8, p.y)}px`, width: `${width}px` }}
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
          <dl class="kv">{fields.slice(0, 8).map(([k, v]) => [<dt>{k}</dt>, <dd>{fmtValue(v)}</dd>])}</dl>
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
