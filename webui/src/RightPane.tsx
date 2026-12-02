import { useEffect, useRef, useState } from 'preact/hooks'
import { api, type Job } from './api'
import { duration } from './util'

export interface LogTarget { id?: string; job?: number; title: string }

interface Props {
  jobs: Job[]
  log: LogTarget | null
  setLog: (t: LogTarget | null) => void
  onClear: () => void
}

export function RightPane(p: Props) {
  const [open, setOpen] = useState<number | null>(null)
  const latest = p.jobs[0]?.n
  useEffect(() => { if (latest !== undefined) setOpen(latest) }, [latest])
  return (
    <div class="pane-body right-body">
      <div class="pane-head">
        <h3>Jobs</h3>
        {p.jobs.some((j) => j.status !== 'running') && <button class="link" onClick={p.onClear}>Clear finished</button>}
      </div>
      <ul class="jobs" data-testid="jobs">
        {p.jobs.length === 0 && <li class="muted pad">Builds, actions and commands you start appear here, with their output.</li>}
        {p.jobs.map((j) => (
          <li class={`job s-${j.status}${open === j.n ? ' open' : ''}`}>
            <button class="job-head" onClick={() => setOpen(open === j.n ? null : j.n)} aria-expanded={open === j.n}>
              <i class="dot" />
              <code>{j.line}</code>
              <span class="muted when">{j.status === 'running' ? 'running' : ''} {duration(j.started, j.ended)}</span>
            </button>
            {Object.keys(j.counts).length > 0 && (
              <div class="counts">{Object.entries(j.counts).map(([k, v]) => <span class="tag">{v} {k}</span>)}</div>
            )}
            {open === j.n && (
              <div class="job-body">
                {j.error && <pre class="out err">{j.error}</pre>}
                {j.output && <pre class="out">{j.output}</pre>}
                {!j.error && !j.output && j.status === 'running' && <p class="muted">Running…</p>}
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
