import { useCallback, useEffect, useMemo, useRef, useState } from 'preact/hooks'
import { DEMO, api, resultIds, type Describe, type NodeDetail, type State, type Status } from './api'
import { CommandLine } from './CommandLine'
import { Composer, type Prefill } from './Composer'
import { GraphPane } from './Graph'
import { FilterPanel, NO_FILTERS, activeFilters, clearFilters, pick, pickProps, pointMatch, searchMatch, searchText, type Filters } from './FilterPanel'
import { LeftPane } from './LeftPane'
import { RightPane, type Highlight, type LogTarget } from './RightPane'
import { STATUS, STATUS_ORDER, lineage, load, pointLabels, save, withDeps } from './util'

type Theme = 'auto' | 'light' | 'dark'
type Tab = 'browse' | 'graph' | 'jobs'
interface Panes { left: number; right: number; leftOpen: boolean; rightOpen: boolean }

function useMedia(q: string): boolean {
  const [m, setM] = useState(() => window.matchMedia(q).matches)
  useEffect(() => {
    const mq = window.matchMedia(q)
    const on = () => setM(mq.matches)
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [q])
  return m
}


export function App() {
  const [state, setState] = useState<State | null>(null)
  const [describe, setDescribe] = useState<Describe | null>(null)
  const [offline, setOffline] = useState<string | null>(null)
  const [selected, setSelected] = useState<string | null>(null)
  const [detail, setDetail] = useState<NodeDetail | null>(null)
  const [filters, setFilters] = useState<Filters>(NO_FILTERS)
  const [dir, setDir] = useState<'LR' | 'TB'>(() => load('dir', 'LR'))
  const [theme, setTheme] = useState<Theme>(() => load('theme', 'auto'))
  const [panes, setPanes] = useState<Panes>(() => load('panes', { left: 300, right: 360, leftOpen: true, rightOpen: true }))
  const [tab, setTab] = useState<Tab>('graph')
  const [composer, setComposer] = useState<Prefill | null>(null)
  const [filterSheet, setFilterSheet] = useState(false)
  const [log, setLog] = useState<LogTarget | null>(null)
  const [hl, setHl] = useState<Highlight | null>(null)                 // under the pointer in the jobs pane
  const [flash, setFlash] = useState<Highlight | null>(null)           // a job that just finished
  const [focus, setFocus] = useState<{ ids: string[]; n: number } | null>(null)
  const [toast, setToast] = useState<{ text: string; tone: string } | null>(null)
  const mobile = useMedia('(max-width: 820px)')
  const canHover = useMedia('(hover: hover) and (pointer: fine)')
  const searchRef = useRef<HTMLInputElement>(null)
  const cmdRef = useRef<HTMLInputElement>(null)

  const refresh = useCallback(async (fresh = false) => {
    try {
      setState(await api.state(fresh))
      setOffline(null)
    } catch (e) {
      setOffline((e as Error).message)
    }
  }, [])
  useEffect(() => {
    api.describe().then(setDescribe).catch((e) => setOffline(e.message))
    refresh()
    const onFocus = () => document.visibilityState === 'visible' && refresh(true)
    document.addEventListener('visibilitychange', onFocus)
    return () => document.removeEventListener('visibilitychange', onFocus)
  }, [])
  useEffect(() => {
    if (DEMO) return
    // no polling while the tab is hidden; coming back refreshes (above)
    const t = setInterval(() => { if (!document.hidden) refresh() }, state?.busy ? 1200 : state?.planning ? 2000 : 10000)
    return () => clearInterval(t)
  }, [state?.busy, state?.planning])

  useEffect(() => {
    const root = document.documentElement
    theme === 'auto' ? delete root.dataset.theme : (root.dataset.theme = theme)
    save('theme', theme)
  }, [theme])
  useEffect(() => save('panes', panes), [panes])
  useEffect(() => save('dir', dir), [dir])

  const showToast = (text: string, tone = 'ok') => {
    setToast({ text, tone })
    window.setTimeout(() => setToast((t) => (t?.text === text ? null : t)), 3500)
  }

  // detail cache, invalidated when a node's status or the set of finished jobs changes
  const cache = useRef(new Map<string, Promise<NodeDetail>>())
  const jobsSig = state?.jobs.map((j) => `${j.n}${j.status}`).join() ?? ''
  const nodes = state?.nodes ?? []
  const byId = useMemo(() => new Map(nodes.map((n) => [n.id, n])), [nodes])
  const getDetail = useCallback((id: string) => {
    const key = `${id}|${byId.get(id)?.status}|${jobsSig}`
    if (!cache.current.has(key)) {
      cache.current.set(key, api.node(id).catch((e) => { cache.current.delete(key); throw e }))
    }
    return cache.current.get(key)!
  }, [byId, jobsSig])
  useEffect(() => {
    if (!selected || !byId.has(selected)) { setDetail(null); return }
    let live = true
    getDetail(selected).then((d) => live && setDetail(d)).catch(() => live && setDetail(null))
    return () => { live = false }
  }, [selected, getDetail])

  // what the graph shows; the selection matters only to the lineage filter, so selecting doesn't
  // make a new node list (which would redo labels and redraw the graph)
  const lineageOf = filters.lineage ? selected : null
  // filters first, then search on top, so typing doesn't make a new node list unless it hides
  const base = useMemo(() => {
    let ns = nodes
    const req = state?.requests.find((r) => r.line === filters.request)
    if (req) { const keep = withDeps(nodes, req.nodes); ns = ns.filter((n) => keep.has(n.id)) }
    if (filters.statuses.size) ns = ns.filter((n) => filters.statuses.has(n.status))
    if (filters.notStatuses.size) ns = ns.filter((n) => !filters.notStatuses.has(n.status))
    if (filters.kinds.size) ns = ns.filter((n) => filters.kinds.has(n.kind))
    if (filters.notKinds.size) ns = ns.filter((n) => !filters.notKinds.has(n.kind))
    if (Object.keys(filters.point).length || Object.keys(filters.notPoint).length) ns = ns.filter((n) => pointMatch(n, filters))
    if (lineageOf && byId.has(lineageOf)) { const lin = lineage(nodes, lineageOf); ns = ns.filter((n) => lin.has(n.id)) }
    return ns
  }, [nodes, filters.request, filters.statuses, filters.kinds, filters.point, filters.strict, filters.notStatuses,
    filters.notKinds, filters.notPoint, lineageOf, state?.requests])
  const q = filters.search.trim().toLowerCase()
  const searching = q !== ''
  const texts = useMemo(() => (searching ? new Map(nodes.map((n) => [n.id, searchText(n)])) : null), [nodes, searching])
  const view = useMemo(() => {
    if (!q) return { nodes: base, dim: null }
    const match = (n: typeof nodes[number]) => searchMatch(n, q, texts?.get(n.id) ?? '')
    if (filters.hide) return { nodes: base.filter(match), dim: null }
    return { nodes: base, dim: new Set(base.filter((n) => !match(n)).map((n) => n.id)) }
  }, [base, q, filters.hide, texts])
  const labels = useMemo(() => pointLabels(view.nodes), [view.nodes])
  const active = activeFilters(filters)
  const related = useMemo(() => (selected && byId.has(selected) && !filters.lineage ? lineage(view.nodes, selected) : null), [selected, view.nodes, filters.lineage])
  const fitKey = useMemo(() => `${dir}|${view.nodes.map((n) => n.id).sort().join()}`, [dir, view.nodes])
  const dependents = useMemo(() => (selected ? nodes.filter((n) => n.deps.includes(selected)) : []), [selected, nodes])

  const runCommand = async (line: string): Promise<string | null> => {
    try {
      const r = await api.command(line)
      if (r.job !== undefined) {
        showToast(`Job ${r.job} started: ${line}`)
        setPanes((p) => ({ ...p, rightOpen: true }))
      } else if (r.watched) {
        showToast('Planned: the request is in the graph')
      }
      await refresh()
      return null
    } catch (e) {
      showToast((e as Error).message, 'bad')
      return (e as Error).message
    }
  }

  const select = (id: string | null) => {
    setSelected(id)
    if (id && log?.id && log.id !== id) setLog(null)
  }
  const openLog = (id: string) => {
    setLog({ id, title: `log · ${byId.get(id)?.kind ?? id.slice(0, 8)}` })
    if (mobile) setTab('jobs'); else setPanes((p) => ({ ...p, rightOpen: true }))
  }

  // center the graph on some nodes (a job's results), optionally selecting one; say if filters hide them
  const focusOn = (ids: string[], sel?: string) => {
    const shown = new Set(view.nodes.map((n) => n.id))
    const hidden = ids.filter((id) => !shown.has(id)).length
    if (hidden) showToast(`${hidden === ids.length ? 'They are' : `${hidden} of them are`} hidden by the filters`, 'warn')
    if (sel) select(sel)
    setFocus({ ids, n: Date.now() })
    if (mobile) setTab('graph')
  }

  // a job that finishes brings its results into view, lit up for a moment
  const seen = useRef(new Map<number, string>())
  useEffect(() => {
    for (const j of state?.jobs ?? []) {
      const was = seen.current.get(j.n)
      seen.current.set(j.n, j.status)
      const ids = resultIds(j.result)
      if (was === 'running' && j.status !== 'running' && ids.length && j.result?.type !== 'do') {
        const mine = { ids: new Set(ids), values: {} }
        setFocus({ ids, n: Date.now() })
        setFlash(mine)
        window.setTimeout(() => setFlash((f) => (f === mine ? null : f)), 2500)
      }
    }
  }, [state?.jobs])
  const lit = hl ?? flash

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = (e.target as HTMLElement).closest('input, textarea, select')
      if (e.key === '/' && !typing) { e.preventDefault(); if (mobile) setTab('browse'); setTimeout(() => searchRef.current?.focus()) }
      else if (e.key === ':' && !typing) { e.preventDefault(); if (mobile) setTab('graph'); setTimeout(() => cmdRef.current?.focus()) }
      else if (e.key === 'Escape' && !typing) { setComposer(null); setSelected(null) }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [mobile])

  const resize = (side: 'left' | 'right') => (e: PointerEvent) => {
    const x0 = e.clientX, w0 = panes[side]
    const move = (ev: PointerEvent) => {
      const w = Math.round(Math.min(Math.max(w0 + (side === 'left' ? 1 : -1) * (ev.clientX - x0), 220), window.innerWidth * 0.45))
      setPanes((p) => ({ ...p, [side]: w, [`${side}Open`]: true }))
    }
    const up = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up) }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
  }
  const toggle = (side: 'left' | 'right') => setPanes((p) => ({ ...p, [`${side}Open`]: !p[`${side}Open` as const] }))

  const counts = new Map<Status, number>()
  for (const n of nodes) counts.set(n.status, (counts.get(n.status) ?? 0) + 1)
  const running = state?.jobs.filter((j) => j.status === 'running').length ?? 0
  const suggestions = describe ? [
    ...Object.keys(describe.kinds).flatMap((k) => [`get ${k}`, `get ${k} --dry`, `show ${k}`]),
    ...describe.actions.flatMap((a) => [`do ${a.name}`, `do ${a.name} --dry`]), 'ls', 'check', 'gc', 'runs',
  ] : []
  const sel = selected ? byId.get(selected) ?? null : null
  const cols = mobile ? undefined : `${panes.leftOpen ? `${panes.left}px` : '36px'} 5px minmax(0,1fr) 5px ${panes.rightOpen ? `${panes.right}px` : '36px'}`

  const left = (
    <aside class="pane left" aria-label="Browse">
      {!mobile && <PaneHead title="Browse" open={panes.leftOpen} side="left" onToggle={() => toggle('left')} />}
      {(mobile || panes.leftOpen) && state && (
        <LeftPane state={state} describe={describe} filters={filters} setFilters={setFilters} selected={sel} detail={detail}
          dependents={dependents} onSelect={(id) => { select(id); if (mobile) setTab('graph') }} onCommand={runCommand}
          onUnwatch={async (line) => { try { await api.unwatch(line); if (filters.request === line) setFilters({ ...filters, request: null }); refresh() } catch (e) { showToast((e as Error).message, 'bad') } }}
          onLog={openLog} hlValues={lit?.values}
          onCompose={(pre) => setComposer(pre ?? {})} searchRef={searchRef} />
      )}
    </aside>
  )
  const right = (
    <aside class="pane right" aria-label="Jobs and output">
      {!mobile && <PaneHead title="Output" open={panes.rightOpen} side="right" onToggle={() => toggle('right')} />}
      {(mobile || panes.rightOpen) && (
        <RightPane jobs={state?.jobs ?? []} log={log} setLog={setLog} selected={selected} root={state?.project.root}
          onHighlight={setHl} onFocus={focusOn} onLog={openLog}
          onClear={async () => { try { await api.clear(); refresh() } catch (e) { showToast((e as Error).message, 'bad') } }} />
      )}
    </aside>
  )
  const center = (
    <section class="center" aria-label="Graph">
      {offline && !state ? (
        <div class="empty"><strong>Can't reach the project.</strong><p class="muted">{offline}. Is <code>xflow web</code> still running?</p></div>
      ) : (
        <GraphPane nodes={view.nodes} labels={labels} selected={selected} dim={view.dim} related={related} dir={dir} root={state?.project.root}
          highlight={lit?.ids ?? null} focus={focus}
          fitKey={fitKey} canHover={canHover} onSelect={select} onDetails={() => setTab('browse')}
          onToggleDir={() => setDir(dir === 'LR' ? 'TB' : 'LR')} detail={getDetail}
          tools={<>
            <button class={`filter-btn${active ? ' on' : ''}`} title="Filter by status, kind, variant or param"
              onClick={() => mobile ? setFilterSheet(true) : (setPanes((p) => ({ ...p, leftOpen: true })), setTimeout(() => searchRef.current?.focus()))}>
              Filter{active ? ` · ${active}` : ''}
            </button>
            {active > 0 && <button aria-label="Clear filters" title="Clear filters" onClick={() => setFilters(clearFilters(filters))}>×</button>}
          </>}
          empty={nodes.length === 0 ? (
            <>
              <strong>Nothing stored or requested yet.</strong>
              <p class="muted">Plan or build something with <button class="link" onClick={() => setComposer({})}>New request</button> or the command line below.</p>
            </>
          ) : <><strong>No artifacts match the filters.</strong><p><button class="link" onClick={() => setFilters(clearFilters(filters))}>Clear filters</button></p></>} />
      )}
      <button class="overlay new primary" onClick={() => setComposer({})} disabled={!describe}>+ New</button>
      <CommandLine onRun={runCommand} suggestions={suggestions} inputRef={cmdRef} />
    </section>
  )

  return (
    <div class={`app${mobile ? ' mobile' : ''}`}>
      <header class="top">
        <div class="brand">
          <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true"><circle cx="4" cy="8" r="2.6" class="logo-a" /><circle cx="12" cy="4" r="2.6" class="logo-b" /><circle cx="12" cy="12" r="2.6" class="logo-c" /><path d="M6.4 7 9.6 5M6.4 9l3.2 2" class="logo-l" /></svg>
          <strong>pycrossflow</strong>
          <span class="proj" title={state?.project.root}>{state?.project.name ?? '…'}</span>
          {DEMO && <span class="badge">demo snapshot</span>}
          {state?.planning && (
            <span class="badge" title="Planning the stored artifacts and requests in the background. The page and commands work meanwhile.">
              {nodes.some((n) => n.status === 'checking') ? 'checking statuses…' : 'updating…'}
            </span>
          )}
          {state?.plan_error && <span class="badge t-bad" title={state.plan_error}>planning failed</span>}
        </div>
        <div class="pills" aria-label="Status counts">
          {STATUS_ORDER.filter((s) => counts.has(s)).map((s) => {
            const { class: c, ...props } = pickProps(filters.statuses.has(s) ? 'on' : filters.notStatuses.has(s) ? 'not' : 'off', (hide) => {
              const [statuses, notStatuses] = pick(filters.statuses, filters.notStatuses, s, hide)
              setFilters({ ...filters, statuses, notStatuses })
            }, STATUS[s].hint)
            return (
              <button class={`pill t-${STATUS[s].tone}${c}`} {...props}>
                <i class="dot" />{counts.get(s)} <span class="lbl">{s}</span>
              </button>
            )
          })}
        </div>
        <div class="actions">
          <button title="Refresh" aria-label="Refresh" onClick={() => refresh(true)}>↻</button>
          {!mobile && !DEMO && (
            <button title="Re-import the project after editing it" onClick={async () => { try { await api.reload(); api.describe().then(setDescribe); refresh(); showToast('Project reloaded') } catch (e) { showToast((e as Error).message, 'bad') } }}>Reload</button>
          )}
          <button title={`Theme: ${theme}`} aria-label={`Theme: ${theme}`} onClick={() => setTheme(theme === 'auto' ? 'light' : theme === 'light' ? 'dark' : 'auto')}>
            <svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" class="theme-icon">
              <circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="1.5" />
              {theme !== 'light' && <path d={theme === 'dark' ? 'M8 2a6 6 0 0 1 0 12a6 6 0 0 1 0-12z' : 'M8 2a6 6 0 0 1 0 12z'} fill="currentColor" />}
            </svg>
          </button>
        </div>
      </header>

      {mobile ? (
        <main class="panes single">{tab === 'browse' ? left : tab === 'jobs' ? right : center}</main>
      ) : (
        <main class="panes" style={{ gridTemplateColumns: cols }}>
          {left}
          <div class="resizer" role="separator" aria-orientation="vertical" title="Drag to resize, double-click to collapse"
            onPointerDown={resize('left')} onDblClick={() => toggle('left')} />
          {center}
          <div class="resizer" role="separator" aria-orientation="vertical" title="Drag to resize, double-click to collapse"
            onPointerDown={resize('right')} onDblClick={() => toggle('right')} />
          {right}
        </main>
      )}

      {mobile && (
        <nav class="tabs" aria-label="Panes">
          {(['browse', 'graph', 'jobs'] as Tab[]).map((t) => (
            <button class={tab === t ? 'on' : ''} aria-current={tab === t ? 'page' : undefined} onClick={() => setTab(t)}>
              {t === 'browse' ? 'Browse' : t === 'graph' ? 'Graph' : 'Jobs'}
              {t === 'jobs' && running > 0 && <span class="badge t-run">{running}</span>}
              {t === 'browse' && sel && <i class="seldot" />}
            </button>
          ))}
        </nav>
      )}

      {filterSheet && (
        <div class="overlay sheet-wrap" onClick={(e) => e.target === e.currentTarget && setFilterSheet(false)}>
          <div class="sheet" role="dialog" aria-label="Filters" onKeyDown={(e) => e.key === 'Escape' && setFilterSheet(false)}>
            <div class="sheet-head">
              <strong>Filters</strong>
              <button class="mini" aria-label="Close" onClick={() => setFilterSheet(false)}>×</button>
            </div>
            <div class="sheet-body"><FilterPanel nodes={nodes} filters={filters} setFilters={setFilters} hlValues={lit?.values} /></div>
            <div class="sheet-foot">
              <span class="muted">{view.nodes.length} of {nodes.length} artifacts</span>
              <button class="primary" onClick={() => setFilterSheet(false)}>Show</button>
            </div>
          </div>
        </div>
      )}
      {composer && describe && <Composer d={describe} prefill={composer} onClose={() => setComposer(null)}
        onRun={async (line) => (await runCommand(line)) === null} />}
      {toast && <div class={`toast t-${toast.tone}`} role="status">{toast.text}</div>}
    </div>
  )
}

function PaneHead(p: { title: string; open: boolean; side: 'left' | 'right'; onToggle: () => void }) {
  const arrow = (p.side === 'left') === p.open ? '‹' : '›'
  return (
    <div class={`pane-title${p.open ? '' : ' rail'}`}>
      {p.open && <span>{p.title}</span>}
      <button class="mini" onClick={p.onToggle} aria-label={`${p.open ? 'Collapse' : 'Expand'} ${p.title}`}
        title={`${p.open ? 'Collapse' : 'Expand'} ${p.title.toLowerCase()}`}>{arrow}</button>
      {!p.open && <span class="rail-label">{p.title}</span>}
    </div>
  )
}
