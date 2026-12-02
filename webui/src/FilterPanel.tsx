import { useMemo, useState } from 'preact/hooks'
import type { GNode, Status } from './api'
import { STATUS, STATUS_ORDER, fmtValue } from './util'

export interface Filters {
  search: string
  statuses: Set<Status>
  kinds: Set<string>
  point: Record<string, string[]>   // key -> values; an artifact must use one of them
  strict: boolean                   // also hide artifacts that don't use a filtered key
  hide: boolean
  lineage: boolean
  request: string | null
}

export const NO_FILTERS: Filters = {
  search: '', statuses: new Set(), kinds: new Set(), point: {}, strict: false, hide: false, lineage: false, request: null,
}

/** How many filters are on (for badges). */
export function activeFilters(f: Filters): number {
  return (f.search ? 1 : 0) + f.statuses.size + f.kinds.size + (f.lineage ? 1 : 0) + (f.request ? 1 : 0) +
    Object.values(f.point).reduce((a, v) => a + v.length, 0)
}

/** All filters off; display preferences (hide, strict) kept. */
export function clearFilters(f: Filters): Filters {
  return { ...NO_FILTERS, hide: f.hide, strict: f.strict }
}

/** Does `n` pass the point filter? Keys it doesn't use pass unless `strict`. */
export function pointMatch(n: GNode, f: Filters): boolean {
  for (const [k, vals] of Object.entries(f.point)) {
    if (!vals.length) continue
    const used = n.uses?.[k]
    if (!used) {
      if (f.strict) return false
      continue
    }
    if (!used.some((v) => vals.includes(fmtValue(v)))) return false
  }
  return true
}

/** The text search looks in, lowercased: kind, rule, and each point and used value as key=value.
 *  Built once per state, so a keystroke is one `includes` per node. */
export function searchText(n: GNode): string {
  const kv = (o: Record<string, unknown>) => Object.entries(o).flatMap(([k, v]) =>
    (Array.isArray(v) && o === n.uses ? v : [v]).map((x) => `${k}=${fmtValue(x)}`))
  return [n.kind, n.rule, ...kv(n.point), ...kv(n.uses ?? {})].join('\0').toLowerCase()
}

/** Does `n` match the (lowercase) search `q`: an id prefix, or part of its search text? */
export function searchMatch(n: GNode, q: string, text: string): boolean {
  return n.id.startsWith(q) || text.includes(q)
}

function toggle<T>(s: Set<T>, v: T): Set<T> {
  const n = new Set(s)
  n.has(v) ? n.delete(v) : n.add(v)
  return n
}

interface Props {
  nodes: GNode[]
  filters: Filters
  setFilters: (f: Filters) => void
  searchRef?: preact.RefObject<HTMLInputElement | null>
}

/** Search, status, kind and point filters: in the Browse pane, and in the phone's filter sheet. */
export function FilterPanel(p: Props) {
  const f = p.filters
  const set = (patch: Partial<Filters>) => p.setFilters({ ...f, ...patch })
  const kinds = new Map<string, number>()
  const statuses = new Map<Status, number>()
  for (const n of p.nodes) {
    kinds.set(n.kind, (kinds.get(n.kind) ?? 0) + 1)
    statuses.set(n.status, (statuses.get(n.status) ?? 0) + 1)
  }
  return (
    <div class="filters">
      <input ref={p.searchRef} id={p.searchRef ? 'search' : undefined} type="search" value={f.search}
        placeholder="Search kind, value or id  ( / )" aria-label="Search the graph"
        onInput={(e) => set({ search: (e.target as HTMLInputElement).value })} />
      <div class="fgroup">
        <div class="flabel">Status</div>
        <div class="chips" aria-label="Status filter">
          {STATUS_ORDER.filter((s) => statuses.has(s)).map((s) => (
            <button class={`chip t-${STATUS[s].tone}${f.statuses.has(s) ? ' on' : ''}`} aria-pressed={f.statuses.has(s)}
              title={STATUS[s].hint} onClick={() => set({ statuses: toggle(f.statuses, s) })}>
              <i class="dot" />{s} <span class="n">{statuses.get(s)}</span>
            </button>
          ))}
        </div>
      </div>
      <div class="fgroup">
        <div class="flabel">Kind</div>
        <div class="chips" aria-label="Kind filter">
          {[...kinds.entries()].sort().map(([k, c]) => (
            <button class={`chip${f.kinds.has(k) ? ' on' : ''}`} aria-pressed={f.kinds.has(k)} onClick={() => set({ kinds: toggle(f.kinds, k) })}>
              {k} <span class="n">{c}</span>
            </button>
          ))}
        </div>
      </div>
      <PointFilter {...p} />
      <label class="check"><input type="checkbox" checked={f.hide} onChange={() => set({ hide: !f.hide })} /> hide what the search doesn't match</label>
      <label class="check"><input type="checkbox" checked={f.lineage} onChange={() => set({ lineage: !f.lineage })} /> only the selection's lineage</label>
      {activeFilters(f) > 0 && <button class="link clear" onClick={() => p.setFilters(clearFilters(f))}>Clear filters</button>}
    </div>
  )
}

/** Values listed per key before "+N more". */
const MAX_VALUES = 12

function PointFilter(p: Props) {
  const f = p.filters
  const [all, setAll] = useState(false)
  const [open, setOpen] = useState<Set<string>>(new Set())   // keys showing all their values
  // key -> value -> number of artifacts that use it
  const index = useMemo(() => {
    const m = new Map<string, Map<string, number>>()
    for (const n of p.nodes) {
      for (const [k, vs] of Object.entries(n.uses ?? {})) {
        const vm = m.get(k) ?? new Map<string, number>()
        for (const v of vs) vm.set(fmtValue(v), (vm.get(fmtValue(v)) ?? 0) + 1)
        m.set(k, vm)
      }
    }
    return m
  }, [p.nodes])
  // a group's field that only mirrors the group's variant (one value per variant) adds nothing
  const mirrors = useMemo(() => {
    const out = new Set<string>()
    for (const k of index.keys()) {
      const g = k.split('.')[0]
      if (!k.includes('.') || !index.has(g)) continue
      const seen = new Map<string, string>()
      const consistent = p.nodes.every((n) => {
        const gv = n.uses?.[g], kv = n.uses?.[k]
        if (!gv || !kv || gv.length !== 1 || kv.length !== 1) return true
        const [a, b] = [fmtValue(gv[0]), fmtValue(kv[0])]
        if (seen.has(a) && seen.get(a) !== b) return false
        seen.set(a, b)
        return true
      })
      if (consistent) out.add(k)
    }
    return out
  }, [index, p.nodes])
  const keys = [...index.keys()].sort((a, b) => Number(a.includes('.')) - Number(b.includes('.')) || a.localeCompare(b))
  const shown = keys.filter((k) => all || (f.point[k]?.length ?? 0) > 0 || ((index.get(k)?.size ?? 0) > 1 && !mirrors.has(k)))
  const toggleValue = (k: string, v: string) => {
    const cur = f.point[k] ?? []
    const next = cur.includes(v) ? cur.filter((x) => x !== v) : [...cur, v]
    const point = { ...f.point, [k]: next }
    if (!next.length) delete point[k]
    p.setFilters({ ...f, point })
  }
  if (!keys.length) return null
  return (
    <div class="fgroup">
      <div class="flabel" title="The variants and params artifacts depend on, through their dependencies, defaults included">
        Variants and params
      </div>
      <div class="pointf" aria-label="Point filter">
        {shown.map((k) => (
          <div class="prow">
            <code class="pkey">{k}</code>
            <div class="chips">
              {(() => {
                // most used first; a key with many values shows the first few and the ones picked
                const vals = [...index.get(k)!.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], undefined, { numeric: true }))
                const more = vals.length > MAX_VALUES && !open.has(k)
                const shownVals = more ? vals.filter(([v], i) => i < MAX_VALUES || f.point[k]?.includes(v)) : vals
                return [
                  ...shownVals.map(([v, c]) => {
                    const on = f.point[k]?.includes(v) ?? false
                    return (
                      <button class={`chip val${on ? ' on' : ''}`} aria-pressed={on} title={`${k}=${v}`} onClick={() => toggleValue(k, v)}>
                        <span class="v">{v}</span> <span class="n">{c}</span>
                      </button>
                    )
                  }),
                  more && <button class="link more" onClick={() => setOpen(new Set([...open, k]))}>+{vals.length - shownVals.length} more</button>,
                ]
              })()}
            </div>
          </div>
        ))}
      </div>
      {shown.length < keys.length && !all && (
        <button class="link" onClick={() => setAll(true)}>Show all {keys.length} keys</button>
      )}
      {all && <button class="link" onClick={() => setAll(false)}>Fewer keys</button>}
      {Object.keys(f.point).length > 0 && (
        <label class="check"><input type="checkbox" checked={f.strict} onChange={() => p.setFilters({ ...f, strict: !f.strict })} />
          also hide artifacts that don't use these keys</label>
      )}
    </div>
  )
}
