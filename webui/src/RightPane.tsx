import { useEffect, useRef, useState } from 'preact/hooks'
import { api, resultIds, type Job, type JobResult, type ResultRow, type Status } from './api'
import { STATUS, duration, fmtValue } from './util'
import { PathLink, Value } from './Value'

export interface LogTarget { id?: string; job?: number; title: string }

/** What to light up elsewhere on the page: nodes in the graph, values among the filters. */
export interface Highlight { ids: Set<string>; values: Record<string, string> }

interface Props {
  jobs: Job[]
  log: LogTarget | null
  setLog: (t: LogTarget | null) => void
  onClear: () => void
  selected: string | null
  root?: string
  onHighlight: (h: Highlight | null) => void
  onFocus: (ids: string[], select?: string) => void
  onLog: (id: string) => void
}

/** Rows shown at once in a long sweep's results. */
const MAX_ROWS = 50

export function RightPane(p: Props) {
  const [open, setOpen] = useState<number | null>(null)
  const latest = p.jobs[0]?.n
  useEffect(() => { if (latest !== undefined) setOpen(latest) }, [latest])
  const lightJob = (j: Job) => {
    const ids = resultIds(j.result)
    p.onHighlight(ids.length ? { ids: new Set(ids), values: {} } : null)
  }
  return (
    <div class="pane-body right-body">
      <div class="pane-head">
        <h3>Jobs</h3>
        {p.jobs.some((j) => j.status !== 'running') && <button class="link" onClick={p.onClear}>Clear finished</button>}
      </div>
      <ul class="jobs" data-testid="jobs">
        {p.jobs.length === 0 && <li class="muted pad">Builds, actions and commands you start appear here, with their results.</li>}
        {p.jobs.map((j) => (
          <li class={`job s-${j.status}${open === j.n ? ' open' : ''}`}>
            <button class="job-head" aria-expanded={open === j.n}
              title={resultIds(j.result).length ? 'Click to show its results in the graph' : undefined}
              onPointerEnter={() => lightJob(j)} onPointerLeave={() => p.onHighlight(null)}
              onClick={() => {
                const opening = open !== j.n
                setOpen(opening ? j.n : null)
                const ids = resultIds(j.result)
                if (opening && ids.length) p.onFocus(ids)
              }}>
              <i class="dot" />
              <code>{j.line}</code>
              <span class="muted when">{j.status === 'running' ? 'running' : ''} {duration(j.started, j.ended)}</span>
            </button>
            {Object.keys(j.counts).length > 0 && (
              <div class="counts" title="Every artifact the job decided on, dependencies included">
                {Object.entries(j.counts).map(([k, v]) => <span class="tag">{v} {k}</span>)}
              </div>
            )}
            {open === j.n && (
              <div class="job-body">
                {j.error && <pre class="out err">{j.error}</pre>}
                {j.result && <Result r={j.result} {...p} />}
                {j.output && (j.result
                  ? <details class="raw"><summary>Text output</summary><pre class="out">{j.output}</pre></details>
                  : <pre class="out">{j.output}</pre>)}
                {!j.error && !j.output && j.status === 'running' && <p class="muted">Running… its artifacts show their progress in the graph.</p>}
                {j.log && <button class="mini" onClick={() => p.setLog({ job: j.n, title: `action log · job ${j.n}` })}>Action log</button>}
              </div>
            )}
          </li>
        ))}
      </ul>
      {p.log && <LogView target={p.log} onClose={() => p.setLog(null)} />}
    </div>
  )
}

function tone(status: string): string {
  return STATUS[status as Status]?.tone ?? (status === 'reused' ? 'warn' : 'mute')
}

/** A job's result: one row per requested point (get, show), or an action's inputs (do). Hover
 *  lights the node up in the graph and its values among the filters; a click selects it and
 *  centers the graph on it. */
function Result(p: Props & { r: JobResult }) {
  const [all, setAll] = useState(false)
  const r = p.r
  if (r.type === 'do') {
    return (
      <div class="result">
        <p class="hint">Action <code>{r.action}</code> ran in <PathLink path={r.work} root={p.root} />.</p>
        {r.deps.length > 0 && (
          <ul class="results" data-testid="results">
            {r.deps.map((d) => (
              <li class={`res${d.id === p.selected ? ' sel' : ''}`} data-id={d.id} title="Click to select it in the graph"
                onPointerEnter={() => p.onHighlight({ ids: new Set([d.id]), values: {} })} onPointerLeave={() => p.onHighlight(null)}
                onClick={() => p.onFocus([d.id], d.id)}>
                <div class="res-head"><span class="pv"><b>{d.kind}</b></span><span class={`badge t-${tone(d.status)}`}>{d.status}</span></div>
              </li>
            ))}
          </ul>
        )}
      </div>
    )
  }
  const rows = all ? r.rows : r.rows.slice(0, MAX_ROWS)
  const found = r.rows.filter((x) => x.id).length
  return (
    <div class="result">
      <p class="hint">
        {r.rows.length === 1 ? `1 ${r.kind}` : `${r.rows.length} points of ${r.kind}`}
        {r.type === 'show' ? ', planned: nothing was built' : ''}
        {found > 1 && <> · <button class="link" onClick={() => p.onFocus(resultIds(r))}>show all in the graph</button></>}
      </p>
      <ul class="results" data-testid="results">
        {rows.map((x) => <Row {...p} x={x} swept={r.swept} />)}
      </ul>
      {rows.length < r.rows.length && <button class="link" onClick={() => setAll(true)}>Show all {r.rows.length}</button>}
    </div>
  )
}

function Row(p: Props & { x: ResultRow; swept: string[] }) {
  const { x } = p
  const values = Object.fromEntries(Object.entries(x.point).map(([k, v]) => [k, fmtValue(v)]))
  const keys = p.swept.length ? p.swept : Object.keys(x.point)
  const fields = Object.entries(x.fields ?? {})
  const bad = tone(x.status) === 'bad'
  return (
    <li class={`res${x.id && x.id === p.selected ? ' sel' : ''}${x.id ? '' : ' none'}`} data-id={x.id ?? undefined}
      title={x.id ? 'Click to select it in the graph' : undefined}
      onPointerEnter={() => p.onHighlight({ ids: new Set(x.id ? [x.id] : []), values })}
      onPointerLeave={() => p.onHighlight(null)}
      onClick={(e) => { if (x.id && !(e.target as Element).closest('a, button')) p.onFocus([x.id], x.id) }}>
      <div class="res-head">
        <span class="pv">
          {keys.length === 0 ? <b>{x.kind}</b> : keys.map((k) => <span><span class="k">{k.split('.').pop()}=</span>{values[k] ?? '–'}</span>)}
        </span>
        <span class={`badge t-${tone(x.status)}`} title={x.action ? `would ${x.action}` : undefined}>{x.status}</span>
      </div>
      {x.reason && x.status !== 'built' && x.status !== 'fresh' && (
        <p class={`res-why${bad ? ' bad' : ''}`}>
          {x.reason}
          {bad && x.id && <> <button class="link" onClick={() => p.onLog(x.id!)}>log</button></>}
        </p>
      )}
      {fields.length > 0 && (
        <dl class="kv res-fields">
          {fields.map(([k, v]) => [<dt>{k}</dt>, <dd><Value v={v} paths={x.paths} root={p.root} /></dd>])}
        </dl>
      )}
      {x.out && <div class="res-out">entry <PathLink path={x.out} root={p.root} /></div>}
    </li>
  )
}

function LogView(p: { target: LogTarget; onClose: () => void }) {
  const [text, setText] = useState('')
  const [meta, setMeta] = useState<{ path: string | null; running: boolean }>({ path: null, running: false })
  const [follow, setFollow] = useState(true)
  const pre = useRef<HTMLPreElement>(null)
  const key = `${p.target.id}|${p.target.job}`
  useEffect(() => {
    let live = true, offset = 0, timer = 0
    setText('')
    const tick = async () => {
      if (document.hidden) { timer = window.setTimeout(tick, 1000); return }   // follow again once shown
      try {
        const c = await api.log(p.target, offset)
        if (!live) return
        offset = c.offset
        if (c.text) setText((t) => (t + c.text).slice(-400_000))
        setMeta({ path: c.path, running: c.running })
        if (c.running) timer = window.setTimeout(tick, 1000)
      } catch (e) {
        if (live) setText(String(e))
      }
    }
    tick()
    return () => { live = false; clearTimeout(timer) }
  }, [key])
  useEffect(() => { if (follow && pre.current) pre.current.scrollTop = pre.current.scrollHeight }, [text, follow])
  return (
    <section class="log" data-testid="log">
      <div class="pane-head">
        <h3>{p.target.title}</h3>
        {meta.running && <span class="badge t-run">live</span>}
        <label class="check"><input type="checkbox" checked={follow} onChange={() => setFollow(!follow)} /> follow</label>
        <button class="mini" aria-label="Close log" onClick={p.onClose}>×</button>
      </div>
      {meta.path && <code class="path">{meta.path}</code>}
      <pre ref={pre} class="out logtext">{text || (meta.path ? '(empty so far)' : 'No log for this artifact yet.')}</pre>
    </section>
  )
}
