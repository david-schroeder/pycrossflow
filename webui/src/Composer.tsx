import { useEffect, useMemo, useRef, useState } from 'preact/hooks'
import type { Describe } from './api'
import { commandFor, fmtValue } from './util'

export interface Prefill { kind?: string; action?: string; point?: Record<string, unknown> }

interface Props {
  d: Describe
  prefill: Prefill
  onRun: (line: string) => Promise<boolean>
  onClose: () => void
}

export function Composer(p: Props) {
  const d = p.d
  const kinds = Object.keys(d.kinds)
  const actions = d.actions.map((a) => a.name)
  const [mode, setMode] = useState<'get' | 'do'>(p.prefill.action ? 'do' : 'get')
  const [target, setTarget] = useState(p.prefill.action ?? p.prefill.kind ?? kinds[0] ?? '')
  const [values, setValues] = useState<Record<string, string>>(() => {
    const v: Record<string, string> = {}
    for (const [k, x] of Object.entries(p.prefill.point ?? {})) v[k] = fmtValue(x)
    return v
  })
  const [literal] = useState<Set<string>>(() => new Set(
    Object.entries(p.prefill.point ?? {}).filter(([, x]) => typeof x === 'string' && /[,*]/.test(x)).map(([k]) => k)))
  const [stale, setStale] = useState('auto')
  const [rebuild, setRebuild] = useState('')
  const [busy, setBusy] = useState(false)
  const first = useRef<HTMLSelectElement>(null)
  useEffect(() => first.current?.focus(), [])

  const set = (k: string, v: string) => setValues((old) => ({ ...old, [k]: v }))
  const toggleIn = (k: string, item: string) => {
    const cur = (values[k] ?? '').split(',').filter((x) => x && x !== '*')
    set(k, (cur.includes(item) ? cur.filter((x) => x !== item) : [...cur, item]).join(','))
  }

  const assign = useMemo(() => Object.entries(values).filter(([, v]) => v.trim() !== '').map(([k, v]) =>
    literal.has(k) && v !== '*' ? `${k}:=${JSON.stringify(v)}` : `${k}=${v.trim()}`), [values, literal])
  const flags = mode === 'get' ? [...(stale !== 'auto' ? ['--stale', stale] : []), ...(rebuild.trim() === '*' ? ['--rebuild'] : rebuild.trim() ? [`--rebuild=${rebuild.trim()}`] : [])] : []
  const line = target ? commandFor(mode, target, assign, flags) : ''

  const run = async (dry: boolean) => {
    setBusy(true)
    const ok = await p.onRun(dry ? `${line} --dry` : line)
    setBusy(false)
    if (ok) p.onClose()
  }

  const selectedVariants = (g: string) => {
    const v = (values[g] ?? '').split(',').filter(Boolean)
    return v.length && v[0] !== '*' ? v : [d.groups[g].default ?? ''].filter(Boolean)
  }

  // a group's fields that the selected (or default) variants have
  const fieldsOf = (g: string) => Object.entries(d.groups[g].fields).filter(([f]) =>
    selectedVariants(g).some((v) => f in (d.groups[g].variants[v]?.values ?? {})) || !selectedVariants(g).length)

  return (
    <div class="overlay sheet-wrap" onClick={(e) => e.target === e.currentTarget && p.onClose()}>
      <form class="sheet" aria-label="New request" onSubmit={(e) => { e.preventDefault(); run(false) }}
        onKeyDown={(e) => e.key === 'Escape' && p.onClose()}>
        <div class="sheet-head">
          <div class="seg" role="tablist">
            <button type="button" role="tab" aria-selected={mode === 'get'} class={mode === 'get' ? 'on' : ''}
              onClick={() => { setMode('get'); setTarget(kinds.includes(target) ? target : kinds[0]) }}>Build artifacts</button>
            <button type="button" role="tab" aria-selected={mode === 'do'} class={mode === 'do' ? 'on' : ''} disabled={!actions.length}
              onClick={() => { setMode('do'); setTarget(actions.includes(target) ? target : actions[0]) }}>Run an action</button>
          </div>
          <button type="button" class="mini" aria-label="Close" onClick={p.onClose}>×</button>
        </div>
        <div class="sheet-body">
          <label class="field">
            <span>{mode === 'get' ? 'Kind' : 'Action'}</span>
            <select id="composer-target" ref={first} value={target} onChange={(e) => setTarget((e.target as HTMLSelectElement).value)}>
              {(mode === 'get' ? kinds : actions).map((k) => <option value={k}>{k}</option>)}
            </select>
          </label>
          <p class="muted">{mode === 'get' ? `fields: ${Object.keys(d.kinds[target]?.fields ?? {}).join(', ')}` : d.actions.find((a) => a.name === target)?.doc}</p>

          <h4>Variants <span class="muted">— several = a sweep</span></h4>
          {Object.entries(d.groups).map(([g, info]) => (
            <div class="group">
              <div class="group-name">{g}</div>
              <div class="chips">
                {Object.keys(info.variants).map((v) => {
                  const chosen = (values[g] ?? '').split(',').includes(v) || values[g] === '*'
                  return (
                    <button type="button" class={`chip${chosen ? ' on' : ''}${v === info.default ? ' def' : ''}`} aria-pressed={chosen}
                      title={v === info.default ? 'default' : undefined} onClick={() => toggleIn(g, v)}>{v}</button>
                  )
                })}
                <button type="button" class={`chip${values[g] === '*' ? ' on' : ''}`} onClick={() => set(g, values[g] === '*' ? '' : '*')}>all</button>
              </div>
              {fieldsOf(g).length > 0 && (
                <details class="fields" open={fieldsOf(g).some(([f]) => values[`${g}.${f}`])}>
                <summary>fields <span class="muted">({fieldsOf(g).length})</span></summary>
                <div class="inputs">
                  {fieldsOf(g).map(([f, type]) => {
                    const key = `${g}.${f}`
                    const vs = selectedVariants(g).map((v) => info.variants[v]?.values[f]).filter((x) => x !== undefined)
                    return (
                      <label class="field small">
                        <span>{f} <span class="muted">{type}</span></span>
                        <input id={`in-${key}`} value={values[key] ?? ''} placeholder={[...new Set(vs.map(fmtValue))].join(' / ')}
                          onInput={(e) => set(key, (e.target as HTMLInputElement).value)} />
                      </label>
                    )
                  })}
                </div>
                </details>
              )}
            </div>
          ))}

          <h4>Params <span class="muted">— a,b sweeps; leave empty for the default</span></h4>
          {Object.entries(d.params).map(([ns, info]) => (
            <div class="group">
              <div class="group-name">{ns}</div>
              <div class="inputs">
                {Object.entries(info.fields).map(([f, x]) => {
                  const key = `${ns}.${f}`
                  return (
                    <div class="field small">
                      <label for={`in-${key}`}>{f} <span class="muted">{x.type}</span></label>
                      <input id={`in-${key}`} value={values[key] ?? ''} placeholder={fmtValue(x.default)}
                        onInput={(e) => set(key, (e.target as HTMLInputElement).value)} />
                      {x.domain && x.domain.length <= 24 && (
                        <div class="chips">
                          {x.domain.map((v) => {
                            const s = fmtValue(v)
                            const on = (values[key] ?? '').split(',').includes(s) || values[key] === '*'
                            return <button type="button" class={`chip${on ? ' on' : ''}`} aria-pressed={on} onClick={() => toggleIn(key, s)}>{s}</button>
                          })}
                          <button type="button" class={`chip${values[key] === '*' ? ' on' : ''}`} onClick={() => set(key, values[key] === '*' ? '' : '*')}>all</button>
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            </div>
          ))}

          {mode === 'get' && (
            <>
              <h4>Options</h4>
              <div class="inputs">
                <label class="field small">
                  <span>stale entries</span>
                  <select id="composer-stale" value={stale} onChange={(e) => setStale((e.target as HTMLSelectElement).value)}>
                    <option value="auto">auto (rebuild unless sticky)</option>
                    <option value="reuse">reuse</option>
                    <option value="rebuild">rebuild</option>
                  </select>
                </label>
                <label class="field small">
                  <span>rebuild kinds</span>
                  <input id="composer-rebuild" value={rebuild} placeholder="e.g. syn,pnr; * renews all" title="These kinds are rebuilt even when fresh. * renews everything outdated or stale."
                    onInput={(e) => setRebuild((e.target as HTMLInputElement).value)} />
                </label>
              </div>
            </>
          )}
        </div>
        <div class="sheet-foot">
          <code class="cmd" data-testid="composer-line">xflow {line}</code>
          <div class="row-buttons">
            <button type="button" disabled={busy || !target} onClick={() => run(true)}>Plan</button>
            <button type="submit" class="primary" disabled={busy || !target}>{mode === 'get' ? 'Build' : 'Run'}</button>
          </div>
        </div>
      </form>
    </div>
  )
}
