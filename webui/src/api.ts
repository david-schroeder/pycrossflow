// Types of the JSON API served by pycrossflow.web, and a small client for it.
// In demo mode (`vite build --mode demo`) the client answers from a bundled snapshot
// (demo.json) and refuses commands.

export type Status =
  | 'fresh' | 'built' | 'outdated' | 'stale' | 'missing' | 'queued' | 'running'
  | 'failed' | 'blocked' | 'infeasible' | 'pending' | 'orphan' | 'checking'

export interface GNode {
  id: string
  kind: string
  point: Record<string, unknown>
  status: Status
  action: string | null
  reason: string
  deps: string[]
  rule: string
  sticky?: boolean
  stored: boolean
  uses?: Record<string, unknown[]>   // config the artifact depends on, through its deps
}

export interface Request {
  line: string
  nodes: string[]
  outcomes: Record<string, number>
  reason?: string
  error: string
}

/** One requested point of a `get` or `show` job. */
export interface ResultRow {
  point: Record<string, unknown>
  id: string | null          // its node, if it has one at this point
  kind: string
  status: string             // built, fresh, reused, failed, blocked, infeasible, n/a; show: fresh, outdated, stale, missing
  reason: string
  action?: string | null     // show: use, reuse or build
  fp?: string | null
  reads?: Record<string, unknown>
  out?: string               // its store entry
  fields?: Record<string, unknown>
  paths?: string[]           // which field values are paths
}

export type JobResult =
  | { type: 'get' | 'show'; kind: string; swept: string[]; rows: ResultRow[] }
  | { type: 'do'; action: string; point: Record<string, unknown>; work: string; deps: { id: string; kind: string; status: string }[] }

export interface Job {
  n: number
  line: string
  status: 'running' | 'done' | 'failed'
  started: number
  ended: number | null
  output: string
  error: string
  counts: Record<string, number>
  log: boolean
  result?: JobResult | null
}

/** The nodes (and their values) a job's result is about. */
export function resultIds(r: JobResult | null | undefined): string[] {
  if (!r) return []
  return r.type === 'do' ? r.deps.map((d) => d.id) : r.rows.flatMap((x) => (x.id ? [x.id] : []))
}

export interface State {
  project: { root: string; name: string; store: string }
  nodes: GNode[]
  requests: Request[]
  jobs: Job[]
  busy: boolean
  planning?: boolean     // the server is (re)planning in the background
  plan_error?: string
}

export interface RuleInfo {
  name: string
  module: string
  doc: string
  when: string[]
  kind?: string
  sticky?: boolean
  resources?: Record<string, number>
}

export interface Describe {
  groups: Record<string, {
    doc: string
    default: string | null
    fields: Record<string, string>
    variants: Record<string, { doc: string; values: Record<string, unknown> }>
  }>
  params: Record<string, {
    doc: string
    fields: Record<string, { type: string; default: unknown; domain?: unknown[] }>
  }>
  derived: string[]
  kinds: Record<string, { doc: string; fields: Record<string, string> }>
  rules: RuleInfo[]
  actions: RuleInfo[]
  resources: Record<string, number>
}

export interface NodeDetail {
  id: string
  kind: string
  rule: string | null
  fp: string | null
  entry: string | null
  entries: string[]
  latest: string | null
  out: string | null
  point: Record<string, unknown>
  reads: Record<string, unknown>
  globs: string[]
  files: Record<string, string>
  deps: { id: string; kind: string }[]
  built: { start?: number; seconds?: number; host?: string }
  fields: Record<string, unknown> | null
  absent?: string[]  // fields this build lacks: made by older rule code
  paths?: string[]   // the field values that are paths
  infeasible: string | null
  log: boolean
}

export interface LogChunk {
  text: string
  offset: number
  size: number
  path: string | null
  running: boolean
}

export const DEMO = import.meta.env.MODE === 'demo'

/** Where the server shows a project file in a browser tab (none in the demo). */
export function fileUrl(path: string): string | null {
  return DEMO ? null : `api/file?path=${encodeURIComponent(path)}`
}

interface DemoData {
  describe: Describe
  state: State
  nodes: Record<string, NodeDetail>
  logs: Record<string, string>
  jobLogs: Record<string, string>
}

let demoData: Promise<DemoData> | null = null

async function demoGet(path: string): Promise<unknown> {
  demoData ??= fetch('demo.json').then((r) => r.json())
  const d = await demoData
  const u = new URL(path, 'http://x/')
  const q = (k: string) => u.searchParams.get(k) ?? ''
  switch (u.pathname) {
    case '/api/describe': return d.describe
    case '/api/state': return structuredClone(d.state)   // a new object per poll, like the server's   // a new object per poll, like the server's
    case '/api/node':
      if (!d.nodes[q('id')]) throw new Error('not in the demo snapshot')
      return d.nodes[q('id')]
    case '/api/log': {
      const text = q('job') ? d.jobLogs[q('job')] ?? '' : d.logs[q('id')] ?? ''
      const offset = Number(q('offset')) || 0
      return { text: text.slice(offset), offset: text.length, size: text.length, path: 'demo', running: false }
    }
  }
  throw new Error(`no demo data for ${u.pathname}`)
}

// the last state response: an identical one returns the same object, so nothing re-renders
let lastState: { text: string; value: unknown } | null = null

async function get<T>(path: string): Promise<T> {
  if (DEMO) return (await demoGet(path)) as T
  const r = await fetch(path)
  const text = await r.text()
  const isState = path.startsWith('api/state')
  if (r.ok && isState && lastState?.text === text) return lastState.value as T
  let body: any
  try { body = JSON.parse(text) } catch { body = { error: r.statusText } }
  if (!r.ok) throw new Error(body.error ?? r.statusText)
  if (isState) lastState = { text, value: body }
  return body as T
}

async function post<T>(path: string, body: unknown = {}): Promise<T> {
  if (DEMO) throw new Error('This is a read-only demo snapshot: run `xflow web` in a project to use commands.')
  const r = await fetch(path, { method: 'POST', body: JSON.stringify(body), headers: { 'Content-Type': 'application/json' } })
  const res = await r.json().catch(() => ({ error: r.statusText }))
  if (!r.ok) throw new Error(res.error ?? r.statusText)
  return res as T
}

export const api = {
  describe: () => get<Describe>('api/describe'),
  state: (fresh = false) => get<State>(fresh ? 'api/state?fresh=1' : 'api/state'),
  node: (id: string) => get<NodeDetail>(`api/node?id=${encodeURIComponent(id)}`),
  log: (target: { id?: string; job?: number }, offset: number) =>
    get<LogChunk>(target.job !== undefined
      ? `api/log?job=${target.job}&offset=${offset}`
      : `api/log?id=${encodeURIComponent(target.id ?? '')}&offset=${offset}`),
  command: (line: string) => post<{ job?: number; watched?: boolean }>('api/command', { line }),
  unwatch: (line: string) => post('api/unwatch', { line }),
  clear: () => post('api/clear'),
  reload: () => post('api/reload'),
}
