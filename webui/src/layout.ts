// Graph layout. Small graphs use dagre, whose crossing reduction and edge routing look best but
// whose cost grows steeply (over a minute at a thousand nodes with wide fan-in). Bigger graphs use
// `layered` below: the same layered idea in roughly linear time, without routing long edges
// around nodes.
import { Graph as DGraph, layout as dagreLayout } from '@dagrejs/dagre'

export interface LNode { id: string; deps: string[]; w: number; h: number }
export interface Box { x: number; y: number; w: number; h: number }
/** An edge's path and the bounding box of its endpoints (which contains the curve). */
export interface Edge { from: string; to: string; d: string; x0: number; y0: number; x1: number; y1: number }
export interface Layout { boxes: Map<string, Box>; edges: Edge[]; w: number; h: number }

const NODESEP = 14
const MARGIN = 24
/** Above this many nodes plus edges, dagre gets too slow to wait for. */
export const DAGRE_MAX = 600

export function layout(nodes: LNode[], dir: 'LR' | 'TB'): Layout {
  const ids = new Set(nodes.map((n) => n.id))
  const edges = nodes.reduce((s, n) => s + n.deps.filter((d) => ids.has(d)).length, 0)
  return nodes.length + edges <= DAGRE_MAX ? dagre(nodes, dir) : layered(nodes, dir)
}

function bbox(from: string, to: string, d: string, a: { x: number; y: number }, b: { x: number; y: number }): Edge {
  return { from, to, d, x0: Math.min(a.x, b.x), y0: Math.min(a.y, b.y), x1: Math.max(a.x, b.x), y1: Math.max(a.y, b.y) }
}

function dagre(nodes: LNode[], dir: 'LR' | 'TB'): Layout {
  const g = new DGraph()
  g.setGraph({ rankdir: dir, nodesep: NODESEP, ranksep: dir === 'LR' ? 54 : 40, marginx: MARGIN, marginy: MARGIN })
  g.setDefaultEdgeLabel(() => ({}))
  const ids = new Set(nodes.map((n) => n.id))
  for (const n of nodes) g.setNode(n.id, { width: n.w, height: n.h })
  for (const n of nodes) for (const d of n.deps) if (ids.has(d)) g.setEdge(d, n.id)
  dagreLayout(g)
  const boxes = new Map<string, Box>()
  for (const id of g.nodes()) {
    const v = g.node(id)
    boxes.set(id, { x: v.x - v.width / 2, y: v.y - v.height / 2, w: v.width, h: v.height })
  }
  const out = g.edges().map((e) => {
    const pts: { x: number; y: number }[] = g.edge(e).points ?? []
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity
    for (const p of pts) { x0 = Math.min(x0, p.x); y0 = Math.min(y0, p.y); x1 = Math.max(x1, p.x); y1 = Math.max(y1, p.y) }
    return { from: e.v, to: e.w, d: dagrePath(pts), x0, y0, x1, y1 }
  })
  const gr = g.graph()
  return { boxes, edges: out, w: gr.width ?? 0, h: gr.height ?? 0 }
}

function dagrePath(pts: { x: number; y: number }[]): string {
  if (pts.length < 2) return ''
  let d = `M${pts[0].x},${pts[0].y}`
  for (let i = 1; i < pts.length - 1; i++) {
    const mx = (pts[i].x + pts[i + 1].x) / 2
    const my = (pts[i].y + pts[i + 1].y) / 2
    d += ` Q${pts[i].x},${pts[i].y} ${i === pts.length - 2 ? `${pts[i + 1].x},${pts[i + 1].y}` : `${mx},${my}`}`
  }
  return pts.length === 2 ? `${d} L${pts[1].x},${pts[1].y}` : d
}

/** Layered layout in O((V + E) * passes):
 *  1. ranks by longest path from the sources, then each node pulled as close to its users as
 *     its deps allow (so a leaf input sits next to what reads it, not in the first column);
 *  2. order within ranks by alternating barycenter sweeps (deps' mean position, then users');
 *  3. positions within ranks: each node as near its neighbours' mean as the order and spacing
 *     allow, solved exactly per rank by pooling adjacent violators, alternating directions. */
export function layered(nodes: LNode[], dir: 'LR' | 'TB'): Layout {
  const n = nodes.length
  const index = new Map(nodes.map((v, i) => [v.id, i]))
  const deps = nodes.map((v) => [...new Set(v.deps)].map((d) => index.get(d)).filter((d): d is number => d !== undefined))
  const users: number[][] = nodes.map(() => [])
  deps.forEach((ds, i) => { for (const d of ds) users[d].push(i) })

  // topological order (Kahn); anything left by a cycle goes last
  const indeg = deps.map((d) => d.length)
  const topo: number[] = []
  for (let i = 0; i < n; i++) if (!indeg[i]) topo.push(i)
  for (let h = 0; h < topo.length; h++) for (const u of users[topo[h]]) if (--indeg[u] === 0) topo.push(u)
  if (topo.length < n) { const seen = new Set(topo); for (let i = 0; i < n; i++) if (!seen.has(i)) topo.push(i) }

  // 1. ranks
  const rank = new Array<number>(n).fill(0)
  for (const i of topo) for (const d of deps[i]) rank[i] = Math.max(rank[i], rank[d] + 1)
  for (let t = n - 1; t >= 0; t--) {
    const i = topo[t]
    if (!users[i].length) continue
    let r = Infinity
    for (const u of users[i]) r = Math.min(r, rank[u] - 1)
    if (r > rank[i]) rank[i] = r
  }
  const R = n ? Math.max(...rank) + 1 : 0
  const layers: number[][] = Array.from({ length: R }, () => [])
  for (const i of topo) layers[rank[i]].push(i)

  // 2. order: positions as fractions of the layer, so layers of different sizes compare
  const pos = new Float64Array(n)
  const place = (L: number[]) => L.forEach((i, k) => { pos[i] = (k + 0.5) / L.length })
  layers.forEach(place)
  const sweep = (r: number, nbrs: number[][]) => {
    const L = layers[r]
    const bary = new Map<number, number>()
    for (const i of L) {
      const ns = nbrs[i]
      let s = 0
      for (const j of ns) s += pos[j]
      bary.set(i, ns.length ? s / ns.length : pos[i])
    }
    L.sort((a, b) => bary.get(a)! - bary.get(b)! || pos[a] - pos[b])
    place(L)
  }
  for (let pass = 0; pass < 6; pass++) {
    if (pass % 2 === 0) for (let r = 1; r < R; r++) sweep(r, deps)
    else for (let r = R - 2; r >= 0; r--) sweep(r, users)
  }

  // 3. coordinates: `c` along the rank (y for LR), sizes `s` along it
  const lr = dir === 'LR'
  const s = nodes.map((v) => (lr ? v.h : v.w))
  const c = new Float64Array(n)
  for (const L of layers) { let y = 0; for (const i of L) { c[i] = y + s[i] / 2; y += s[i] + NODESEP } }
  const align = (L: number[], nbrs: number[][]) => {
    // offsets: the least distance of each node's centre from the first's
    const off = new Float64Array(L.length)
    for (let k = 1; k < L.length; k++) off[k] = off[k - 1] + (s[L[k - 1]] + s[L[k]]) / 2 + NODESEP
    // pool adjacent violators on target - offset, which must not decrease
    const val: number[] = [], wt: number[] = [], len: number[] = []
    L.forEach((i, k) => {
      const ns = nbrs[i]
      let t = c[i]
      if (ns.length) { t = 0; for (const j of ns) t += c[j]; t /= ns.length }
      val.push(t - off[k]); wt.push(1); len.push(1)
      while (val.length > 1 && val[val.length - 2] > val[val.length - 1]) {
        const v2 = val.pop()!, w2 = wt.pop()!, l2 = len.pop()!
        const v1 = val.pop()!, w1 = wt.pop()!, l1 = len.pop()!
        val.push((v1 * w1 + v2 * w2) / (w1 + w2)); wt.push(w1 + w2); len.push(l1 + l2)
      }
    })
    let k = 0
    val.forEach((v, b) => { for (let e = 0; e < len[b]; e++, k++) c[L[k]] = v + off[k] })
  }
  for (let pass = 0; pass < 8; pass++) {
    if (pass % 2 === 0) for (let r = 1; r < R; r++) align(layers[r], deps)
    else for (let r = R - 2; r >= 0; r--) align(layers[r], users)
  }

  // ranks across: columns as wide as their widest node (LR), or rows of equal height (TB)
  const thick = layers.map((L) => L.reduce((m, i) => Math.max(m, lr ? nodes[i].w : nodes[i].h), 0))
  const start: number[] = []
  let acc = MARGIN
  for (let r = 0; r < R; r++) { start.push(acc); acc += thick[r] + (lr ? 54 : 40) }
  let lo = Infinity, hi = -Infinity
  for (let i = 0; i < n; i++) { lo = Math.min(lo, c[i] - s[i] / 2); hi = Math.max(hi, c[i] + s[i] / 2) }
  const shift = MARGIN - (n ? lo : 0)

  const boxes = new Map<string, Box>()
  nodes.forEach((v, i) => {
    const across = start[rank[i]] + (thick[rank[i]] - (lr ? v.w : v.h)) / 2
    const along = c[i] + shift - s[i] / 2
    boxes.set(v.id, lr ? { x: across, y: along, w: v.w, h: v.h } : { x: along, y: across, w: v.w, h: v.h })
  })
  const out: Edge[] = []
  nodes.forEach((v, i) => {
    const b = boxes.get(v.id)!
    for (const d of deps[i]) {
      const a = boxes.get(nodes[d].id)!
      const p = lr ? { x: a.x + a.w, y: a.y + a.h / 2 } : { x: a.x + a.w / 2, y: a.y + a.h }
      const q = lr ? { x: b.x, y: b.y + b.h / 2 } : { x: b.x + b.w / 2, y: b.y }
      const k = Math.max(16, ((lr ? q.x - p.x : q.y - p.y)) / 2)
      const path = lr ? `M${p.x},${p.y} C${p.x + k},${p.y} ${q.x - k},${q.y} ${q.x},${q.y}`
        : `M${p.x},${p.y} C${p.x},${p.y + k} ${q.x},${q.y - k} ${q.x},${q.y}`
      out.push(bbox(nodes[d].id, v.id, path, p, q))
    }
  })
  const W = lr ? acc - (R ? (lr ? 54 : 40) : 0) + MARGIN : hi - lo + 2 * MARGIN
  const H = lr ? hi - lo + 2 * MARGIN : acc - (R ? 40 : 0) + MARGIN
  return { boxes, edges: out, w: n ? W : 0, h: n ? H : 0 }
}
