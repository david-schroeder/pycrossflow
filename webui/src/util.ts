import type { GNode, Status } from './api'

export type Tone = 'ok' | 'warn' | 'bad' | 'run' | 'none' | 'mute'

// One entry per status: its colour family and what it means, in the CLI's words.
export const STATUS: Record<Status, { tone: Tone; open: boolean; hint: string }> = {
  fresh: { tone: 'ok', open: false, hint: 'stored and up to date' },
  built: { tone: 'ok', open: false, hint: 'built by a job from this page' },
  outdated: { tone: 'warn', open: false, hint: 'its rule\'s code changed since it was built; reused until --rebuild' },
  stale: { tone: 'warn', open: false, hint: 'its inputs changed since it was built' },
  missing: { tone: 'none', open: true, hint: 'not built yet' },
  queued: { tone: 'run', open: true, hint: 'waiting for its dependencies or resources' },
  running: { tone: 'run', open: false, hint: 'being built' },
  failed: { tone: 'bad', open: false, hint: 'its build failed' },
  blocked: { tone: 'bad', open: true, hint: 'a dependency failed' },
  infeasible: { tone: 'mute', open: false, hint: 'cannot be made at this point (cached)' },
  pending: { tone: 'none', open: true, hint: 'needs a dynamic dependency built first' },
  orphan: { tone: 'mute', open: true, hint: 'stored, but the flow no longer produces it' },
  checking: { tone: 'none', open: false, hint: 'stored; checking whether it is up to date' },
}

export const STATUS_ORDER: Status[] = [
  'running', 'queued', 'failed', 'blocked', 'stale', 'outdated', 'missing', 'pending', 'fresh', 'built', 'checking', 'infeasible', 'orphan',
]

export function fmtValue(v: unknown): string {
  return typeof v === 'string' ? v : JSON.stringify(v)
}

/** Per kind, the values that tell its nodes apart: from what each node uses (variants by name,
 *  group fields by value), or from its point if unknown. Two nodes are told apart by a key only
 *  if both use it with different values; not using a key says nothing a reader can see.
 *  - Keys are picked greedily, the one that tells the most pairs apart first (a variant before a
 *    field on a tie), and labels keep that order, so the most telling value comes first and
 *    survives truncation. A field brings its variant along as a candidate, right before it.
 *  - Each node then drops the keys it doesn't need, fields before variants, last picked first:
 *    `bench=median icache=4096` next to `bench=median cpu=picorv32`. */
export function pointLabels(nodes: GNode[]): Map<string, string> {
  const byKind = new Map<string, GNode[]>()
  for (const n of nodes) {
    const g = byKind.get(n.kind)
    g ? g.push(n) : byKind.set(n.kind, [n])
  }
  const out = new Map<string, string>()
  for (const group of byKind.values()) {
    // an id fixes its point and config, so a kind's labels depend only on which nodes are shown:
    // polls and toggling other kinds reuse them
    const key = group.map((n) => n.id).join()
    let labels = labelCache.get(key)
    if (labels) labelCache.delete(key)   // re-inserted below as the most recent
    else labels = kindLabels(group)
    labelCache.set(key, labels)
    if (labelCache.size > 64) labelCache.delete(labelCache.keys().next().value!)
    group.forEach((n, i) => out.set(n.id, labels[i]))
  }
  return out
}

const labelCache = new Map<string, string[]>()

function kindLabels(group: GNode[]): string[] {
  const isField = (k: string) => k.includes('.')
  const n = group.length
  const rows = group.map((g): Record<string, string> => g.uses
    ? Object.fromEntries(Object.entries(g.uses).map(([k, v]) => [k, v.map(fmtValue).join('|')]))
    : Object.fromEntries(Object.entries(g.point).map(([k, v]) => [k, fmtValue(v)])))
  const keys = [...new Set(rows.flatMap((r) => Object.keys(r)))]
  // Pairs are counted without visiting them (a kind can have thousands of nodes):
  // - each node's values on a list of keys get a class number, equal for equal values, built from
  //   the classes on the list minus its last key (so no strings are joined per node);
  // - nodes that use the same keys share a signature, and two signatures' nodes are told apart only
  //   by the keys both use, so per pair of signatures it's a matter of counting equal classes.
  const codes = new Map<string, Int32Array>()   // key -> value number per node (-1: not used)
  for (const k of keys) {
    const seen = new Map<string, number>()
    const c = new Int32Array(n)
    rows.forEach((r, i) => {
      if (!(k in r)) { c[i] = -1; return }
      let v = seen.get(r[k])
      if (v === undefined) seen.set(r[k], (v = seen.size))
      c[i] = v
    })
    codes.set(k, c)
  }
  const classMemo = new Map<string, Int32Array>([['', new Int32Array(n)]])
  const classes = (ks: string[]): Int32Array => {
    const id = ks.join('\0')
    let c = classMemo.get(id)
    if (!c) {
      const prev = classes(ks.slice(0, -1)), code = codes.get(ks[ks.length - 1])!
      const intern = new Map<number, number>()
      c = new Int32Array(n)
      for (let i = 0; i < n; i++) {
        const t = prev[i] * (n + 2) + code[i] + 1
        let v = intern.get(t)
        if (v === undefined) intern.set(t, (v = intern.size))
        c[i] = v
      }
      classMemo.set(id, c)
    }
    return c
  }
  const sigs = new Map<string, { keys: Set<string>; rows: number[] }>()
  rows.forEach((r, i) => {
    const s = Object.keys(r).sort().join('\0')
    if (!sigs.has(s)) sigs.set(s, { keys: new Set(Object.keys(r)), rows: [] })
    sigs.get(s)!.rows.push(i)
  })
  const sg = [...sigs.values()]
  const countMemo = new Map<string, Map<number, number>>()
  const counts = (g: number, ks: string[]) => {   // class on ks -> nodes of signature g
    const id = `${g}\0${ks.join('\0')}`
    let m = countMemo.get(id)
    if (!m) {
      m = new Map()
      const c = classes(ks)
      for (const i of sg[g].rows) m.set(c[i], (m.get(c[i]) ?? 0) + 1)
      countMemo.set(id, m)
    }
    return m
  }
  const within = (g: number, ks: string[]) => ks.filter((k) => sg[g].keys.has(k))
  const open = (ks: string[]) => {   // pairs that ks doesn't tell apart
    let t = 0
    for (let a = 0; a < sg.length; a++) {
      for (let b = a; b < sg.length; b++) {
        const shared = within(b, within(a, ks))
        if (a === b) for (const c of counts(a, shared).values()) t += (c * (c - 1)) / 2
        else { const mb = counts(b, shared); for (const [p, c] of counts(a, shared)) t += c * (mb.get(p) ?? 0) }
      }
    }
    return t
  }
  const chosen: string[] = []
  const picked: string[] = []   // chosen, minus variants brought along by a field
  for (let left = open([]); left > 0;) {
    const scored = keys.filter((k) => !chosen.includes(k))
      .map((k) => ({ k, n: left - open([...picked, k]) }))
      .filter((s) => s.n > 0)
      .sort((a, b) => b.n - a.n || Number(isField(a.k)) - Number(isField(b.k)) || a.k.localeCompare(b.k))
    if (!scored.length) break
    const k = scored[0].k
    const g = k.split('.')[0]
    if (isField(k) && keys.includes(g) && !chosen.includes(g)) chosen.push(g)
    chosen.push(k)
    picked.push(k)
    left -= scored[0].n
  }
  return rows.map((r, i) => {
    // how many other nodes `r` can't be told apart from with `ks` (all of which `r` uses)
    const confused = (ks: string[]) => sg.reduce((t, _, b) => {
      const shared = within(b, ks)
      return t + (counts(b, shared).get(classes(shared)[i]) ?? 0)
    }, -1)
    let keep = chosen.filter((k) => k in r)
    const base = confused(keep)
    const order = [...keep].reverse().sort((a, b) => Number(isField(b)) - Number(isField(a)))
    for (const k of order) {
      const without = keep.filter((x) => x !== k)
      if (confused(without) <= base) keep = without
    }
    return keep.map((k) => `${k.split('.').pop()}=${r[k]}`).join(' ')
  })
}

/** Quote a token for the backend's shlex.split. */
export function shq(s: string): string {
  return /^[\w@%+=:,./*-]+$/.test(s) ? s : `'${s.replace(/'/g, `'"'"'`)}'`
}

/** CLI assignments that reproduce a point recipe exactly. */
export function assignments(point: Record<string, unknown>): string[] {
  return Object.entries(point).map(([k, v]) =>
    typeof v === 'string' && !/[,*]/.test(v) && v !== '' ? `${k}=${v}` : `${k}:=${JSON.stringify(v)}`)
}

export function commandFor(verb: string, target: string, assign: string[], flags: string[] = []): string {
  return [verb, target, ...assign, ...flags].map(shq).join(' ')
}

export function ago(t: number): string {
  const s = Math.max(0, Date.now() / 1000 - t)
  if (s < 60) return `${Math.round(s)}s ago`
  if (s < 3600) return `${Math.round(s / 60)} min ago`
  if (s < 86400) return `${Math.round(s / 3600)} h ago`
  return new Date(t * 1000).toLocaleDateString()
}

export function duration(a: number, b: number | null): string {
  const s = (b ?? Date.now() / 1000) - a
  return s < 60 ? `${s.toFixed(s < 10 ? 1 : 0)}s` : `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`
}

export function load<T>(key: string, fallback: T): T {
  try {
    const v = localStorage.getItem(`xflow.${key}`)
    return v === null ? fallback : (JSON.parse(v) as T)
  } catch {
    return fallback
  }
}

export function save(key: string, value: unknown): void {
  try {
    localStorage.setItem(`xflow.${key}`, JSON.stringify(value))
  } catch {
    /* storage unavailable: settings just don't persist */
  }
}

/** Ancestors (deps, transitively) and descendants of `id` among `nodes`, plus `id`. */
export function lineage(nodes: GNode[], id: string): Set<string> {
  const byId = new Map(nodes.map((n) => [n.id, n]))
  const users = new Map<string, string[]>()
  for (const n of nodes) for (const d of n.deps) users.set(d, [...(users.get(d) ?? []), n.id])
  const out = new Set<string>([id])
  const walk = (start: string, next: (x: string) => string[]) => {
    const stack = [start]
    while (stack.length) for (const y of next(stack.pop()!)) if (!out.has(y)) { out.add(y); stack.push(y) }
  }
  walk(id, (x) => byId.get(x)?.deps ?? [])
  walk(id, (x) => users.get(x) ?? [])
  return out
}

/** `ids` plus all their dependencies. */
export function withDeps(nodes: GNode[], ids: Iterable<string>): Set<string> {
  const byId = new Map(nodes.map((n) => [n.id, n]))
  const out = new Set<string>()
  const stack = [...ids]
  while (stack.length) {
    const x = stack.pop()!
    if (out.has(x)) continue
    out.add(x)
    stack.push(...(byId.get(x)?.deps ?? []))
  }
  return out
}
