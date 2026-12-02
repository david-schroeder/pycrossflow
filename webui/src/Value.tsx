import { fileUrl } from './api'
import { fmtValue } from './util'

/** A path as a link that opens the file (or directory) in a new tab, shown relative to the
 *  project root. In the demo there's no server to open it, so it's plain text. */
export function PathLink(p: { path: string; root?: string }) {
  const url = fileUrl(p.path)
  const label = p.root && p.path.startsWith(`${p.root}/`) ? p.path.slice(p.root.length + 1) : p.path
  return url
    ? <a class="path" href={url} target="_blank" rel="noopener" title={`Open ${p.path} in a new tab`}>{label}</a>
    : <span class="path" title={p.path}>{label}</span>
}

/** A field value, with the values listed in `paths` as links (also inside lists and dicts).
 *  `max` shortens long lists. */
export function Value(p: { v: unknown; paths?: string[]; root?: string; max?: number }) {
  const { v, max } = p
  const isPath = (x: unknown): x is string => typeof x === 'string' && !!p.paths?.includes(x)
  if (isPath(v)) return <PathLink path={v} root={p.root} />
  if (Array.isArray(v) && v.some(isPath)) {
    const shown = max ? v.slice(0, max) : v
    return (
      <span class="vlist">
        {shown.map((x, i) => <>{i > 0 && ', '}<Value {...p} v={x} /></>)}
        {shown.length < v.length && <span class="muted">, +{v.length - shown.length} more</span>}
      </span>
    )
  }
  if (v && typeof v === 'object' && !Array.isArray(v) && Object.values(v).some(isPath)) {
    return (
      <span class="vlist">
        {Object.entries(v).map(([k, x], i) => <>{i > 0 && ', '}{k}: <Value {...p} v={x} /></>)}
      </span>
    )
  }
  return <>{fmtValue(v)}</>
}
