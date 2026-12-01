import type { GNode, Status } from './api'

export type Tone = 'ok' | 'warn' | 'bad' | 'run' | 'none' | 'mute'

// One entry per status: its colour family and what it means, in the CLI's words.
export const STATUS: Record<Status, { tone: Tone; open: boolean; hint: string }> = {
  fresh: { tone: 'ok', open: false, hint: 'stored and up to date' },
  built: { tone: 'ok', open: false, hint: 'built by a running job' },
  stale: { tone: 'warn', open: false, hint: 'inputs or code changed since it was built' },
  missing: { tone: 'none', open: true, hint: 'not built yet' },
  queued: { tone: 'run', open: true, hint: 'waiting for its dependencies or resources' },
  running: { tone: 'run', open: false, hint: 'being built' },
  failed: { tone: 'bad', open: false, hint: 'its build failed' },
  blocked: { tone: 'bad', open: true, hint: 'a dependency failed' },
  infeasible: { tone: 'mute', open: false, hint: 'cannot be made at this point (cached)' },
  pending: { tone: 'none', open: true, hint: 'needs a dynamic dependency built first' },
  orphan: { tone: 'mute', open: true, hint: 'stored, but the flow no longer produces it' },
}

export const STATUS_ORDER: Status[] = [
  'running', 'queued', 'failed', 'blocked', 'stale', 'missing', 'pending', 'fresh', 'built', 'infeasible', 'orphan',
]

export function fmtValue(v: unknown): string {
  return typeof v === 'string' ? v : JSON.stringify(v)
}

/** Per kind, the values that tell its nodes apart: from what each node uses (variants by name;
 *  a group's fields only where they vary within one variant), or from its point if unknown. */
export function pointLabels(nodes: GNode[]): Map<string, string> {
  const byKind = new Map<string, GNode[]>()
  for (const n of nodes) byKind.set(n.kind, [...(byKind.get(n.kind) ?? []), n])
  const out = new Map<string, string>()
  for (const group of byKind.values()) {
    const vals = (n: GNode): Record<string, string> => n.uses
      ? Object.fromEntries(Object.entries(n.uses).map(([k, v]) => [k, v.map(fmtValue).join('|')]))
      : Object.fromEntries(Object.entries(n.point).map(([k, v]) => [k, fmtValue(v)]))
    const rows = group.map((n) => ({ n, v: vals(n) }))
    const keys = new Set(rows.flatMap((r) => Object.keys(r.v)))
    let varying = [...keys].filter((k) => new Set(rows.map((r) => r.v[k])).size > 1)
    varying = varying.filter((k) => {
      const g = k.split('.')[0]
      if (!k.includes('.') || !varying.includes(g)) return true
      const seen = new Map<string | undefined, string | undefined>()   // variant -> field value
      return rows.some((r) => seen.has(r.v[g]) ? seen.get(r.v[g]) !== r.v[k] : (seen.set(r.v[g], r.v[k]), false))
    }).sort((a, b) => Number(a.includes('.')) - Number(b.includes('.')) || a.localeCompare(b))
    for (const r of rows) {
      out.set(r.n.id, varying.filter((k) => k in r.v).map((k) => `${k.split('.').pop()}=${r.v[k]}`).join(' '))
    }
  }
  return out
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
