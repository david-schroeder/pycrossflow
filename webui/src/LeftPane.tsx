import type { Describe, GNode, NodeDetail, State } from './api'
import { FilterPanel, type Filters } from './FilterPanel'
import { STATUS, assignments, commandFor, fmtValue } from './util'
import { PathLink, Value } from './Value'

interface Props {
  state: State
  describe: Describe | null
  filters: Filters
  setFilters: (f: Filters) => void
  selected: GNode | null
  detail: NodeDetail | null
  dependents: GNode[]
  onSelect: (id: string) => void
  onCommand: (line: string) => void
  onUnwatch: (line: string) => void
  onLog: (id: string) => void
  hlValues?: Record<string, string>
  onCompose: (prefill?: { kind?: string; action?: string; point?: Record<string, unknown> }) => void
  searchRef: preact.RefObject<HTMLInputElement | null>
}

export function LeftPane(p: Props) {
  const f = p.filters
  const set = (patch: Partial<Filters>) => p.setFilters({ ...f, ...patch })
  return (
    <div class="pane-body">
      <section class="block">
        <FilterPanel nodes={p.state.nodes} filters={f} setFilters={p.setFilters} searchRef={p.searchRef} hlValues={p.hlValues} />
      </section>

      <details class="block" open>
        <summary>Requests <span class="n">{p.state.requests.length}</span></summary>
        {p.state.requests.length === 0 && <p class="muted">Plans and builds you start here stay in the graph until you remove them.</p>}
        <ul class="requests">
          {p.state.requests.map((r) => {
            const out = Object.entries(r.outcomes).map(([s, c]) => `${c} ${s}`).join(', ')
            return (
              <li class={f.request === r.line ? 'on' : ''}>
                <button class="req" onClick={() => set({ request: f.request === r.line ? null : r.line })} title="Show only this request's artifacts">
                  <code>{r.line}</code>
                  <span class="muted">{r.error || `${r.nodes.length} artifact${r.nodes.length === 1 ? '' : 's'}${out ? ` · ${out}` : ''}`}</span>
                </button>
                <span class="req-actions">
                  {r.line.startsWith('get ') && <button class="mini" onClick={() => p.onCommand(r.line)} title="Build it">Build</button>}
                  <button class="mini" aria-label="Remove request" title="Remove from the graph" onClick={() => p.onUnwatch(r.line)}>×</button>
                </span>
              </li>
            )
          })}
        </ul>
      </details>

      <details class="block" open>
        <summary>Selection</summary>
        {p.selected ? <Details {...p} node={p.selected} /> : <p class="muted">Select an artifact in the graph to see its fields, config reads, files and dependencies.</p>}
      </details>

      {p.describe && <Project d={p.describe} onCompose={p.onCompose} />}
    </div>
  )
}

function Details(p: Props & { node: GNode }) {
  const n = p.node
  const d = p.detail?.id === n.id ? p.detail : null
  const s = STATUS[n.status]
  const assign = assignments(n.point)
  const build = commandFor('get', n.kind, assign, ['fresh', 'outdated', 'stale'].includes(n.status) ? [`--rebuild=${n.kind}`] : [])
  const root = p.state.project.root
  return (
    <div class="details" data-testid="details">
      <div class="det-head">
        <strong>{n.kind}</strong>
        <span class={`badge t-${s.tone}`}>{n.status}</span>
        {n.sticky && <span class="badge">sticky</span>}
      </div>
      <p class="hint">{n.reason || s.hint}</p>
      <div class="row-buttons">
        <button class="primary" onClick={() => p.onCommand(build)}>{n.status === 'fresh' ? 'Rebuild' : 'Build'}</button>
        <button onClick={() => p.onCompose({ kind: n.kind, point: n.point })}>Vary…</button>
        {d?.log && <button onClick={() => p.onLog(n.id)}>Log</button>}
      </div>
      <code class="cmd" title="The equivalent command">xflow {build}</code>

      <Section title="Point" rows={Object.entries(n.point).map(([k, v]) => [k, fmtValue(v)])} empty="defaults only" />
      {d?.fields && <Section title="Fields" rows={[...Object.entries(d.fields).map(([k, v]) => [k, <Value v={v} paths={d.paths} root={root} />]),
        ...(d.absent ?? []).map((k) => [k, <span class="muted" title="Made by older rule code. Rebuild renews it.">not in this build</span>])]} />}
      {d?.infeasible && <Section title="Infeasible" rows={[['reason', d.infeasible]]} />}
      {d && <Section title="Config reads" rows={Object.entries(d.reads).map(([k, v]) => [k, fmtValue(v)])} empty="reads nothing" />}
      {d && Object.keys(d.files).length > 0 && <Section title="Files" rows={Object.entries(d.files).map(([k, v]) => [<PathLink path={k} />, v.slice(0, 10)])} />}
      <h4>Depends on</h4>
      <ul class="links">
        {n.deps.length === 0 && <li class="muted">nothing</li>}
        {n.deps.map((id) => <li><button class="link" onClick={() => p.onSelect(id)}>{p.state.nodes.find((x) => x.id === id)?.kind ?? id.slice(0, 12)}</button> <code>{id.slice(0, 8)}</code></li>)}
      </ul>
      <h4>Used by</h4>
      <ul class="links">
        {p.dependents.length === 0 && <li class="muted">nothing in view</li>}
        {p.dependents.map((x) => <li><button class="link" onClick={() => p.onSelect(x.id)}>{x.kind}</button> <code>{x.id.slice(0, 8)}</code></li>)}
      </ul>
      <Section title="Store" rows={[
        ['rule', n.rule],
        ['id', n.id],
        ...(d?.fp ? [['fp', d.fp]] : []),
        ...(d?.entry ? [['entry', d.entry]] : []),
        ...(d && d.entries.length > 1 ? [['entries', String(d.entries.length)]] : []),
        ...(d?.out ? [['out', <PathLink path={d.out} root={root} />]] : []),
        ...(d?.built.start ? [['built', `${new Date(d.built.start * 1000).toLocaleString()} in ${d.built.seconds}s`]] : []),
      ]} />
    </div>
  )
}

function Section(p: { title: string; rows: preact.ComponentChildren[][]; empty?: string }) {
  return (
    <>
      <h4>{p.title}</h4>
      {p.rows.length === 0 ? <p class="muted">{p.empty}</p> : (
        <dl class="kv">{p.rows.map(([k, v]) => [<dt>{k}</dt>, <dd>{v}</dd>])}</dl>
      )}
    </>
  )
}

function Project(p: { d: Describe; onCompose: Props['onCompose'] }) {
  const d = p.d
  const modules = (list: Describe['rules']) => {
    const m = new Map<string, Describe['rules']>()
    for (const r of list) m.set(r.module, [...(m.get(r.module) ?? []), r])
    return [...m.entries()]
  }
  return (
    <details class="block project">
      <summary>Project</summary>
      <h4>Groups</h4>
      <dl class="kv">
        {Object.entries(d.groups).map(([k, g]) => [
          <dt>{k}</dt>,
          <dd>{Object.keys(g.variants).map((v) => <span class={`tag${v === g.default ? ' def' : ''}`} title={v === g.default ? 'default' : undefined}>{v}</span>)}</dd>,
        ])}
      </dl>
      <h4>Params</h4>
      <dl class="kv">
        {Object.entries(d.params).flatMap(([ns, p]) => Object.entries(p.fields).map(([f, x]) => [
          <dt>{ns}.{f}</dt>,
          <dd>{fmtValue(x.default)} <span class="muted">{x.type}{x.domain ? ` · ${x.domain.length} values` : ''}</span></dd>,
        ]))}
      </dl>
      <h4>Kinds</h4>
      <ul class="links">
        {Object.entries(d.kinds).map(([k, x]) => (
          <li><button class="link" onClick={() => p.onCompose({ kind: k })}>{k}</button> <span class="muted">{Object.keys(x.fields).join(', ')}</span></li>
        ))}
      </ul>
      {(['rules', 'actions'] as const).map((t) => d[t].length > 0 && (
        <>
          <h4>{t === 'rules' ? 'Rules' : 'Actions'}</h4>
          {modules(d[t]).map(([m, rs]) => (
            <div class="module">
              <div class="muted">{m}</div>
              <ul class="links">
                {rs.map((r) => (
                  <li title={r.doc}>
                    {t === 'actions' ? <button class="link" onClick={() => p.onCompose({ action: r.name })}>{r.name}</button> : <span>{r.name}</span>}
                    {r.kind && <span class="muted"> → {r.kind}</span>}
                    {r.when.length > 0 && <span class="muted"> when {r.when.join(', ')}</span>}
                    {r.sticky && <span class="tag">sticky</span>}
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </>
      ))}
      <h4>Resources</h4>
      <p class="muted">{Object.entries(d.resources).map(([k, v]) => `${k} ${v}`).join(' · ')}</p>
    </details>
  )
}
