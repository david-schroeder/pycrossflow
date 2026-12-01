import { useState } from 'preact/hooks'
import { load, save } from './util'

interface Props {
  onRun: (line: string) => Promise<string | null>
  suggestions: string[]
  inputRef: preact.RefObject<HTMLInputElement | null>
}

/** The xflow command line at the bottom of the graph pane, with history (up/down). */
export function CommandLine(p: Props) {
  const [text, setText] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [history, setHistory] = useState<string[]>(() => load('history', []))
  const [pos, setPos] = useState(-1)
  const submit = async (e: Event) => {
    e.preventDefault()
    const line = text.trim().replace(/^xflow\s+/, '')
    if (!line) return
    const err = await p.onRun(line)
    setError(err)
    if (err === null) {
      const h = [line, ...history.filter((x) => x !== line)].slice(0, 50)
      setHistory(h)
      save('history', h)
      setText('')
      setPos(-1)
    }
  }
  const onKey = (e: KeyboardEvent) => {
    if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      const next = Math.max(-1, Math.min(history.length - 1, pos + (e.key === 'ArrowUp' ? 1 : -1)))
      setPos(next)
      setText(next < 0 ? '' : history[next])
      e.preventDefault()
    } else if (e.key === 'Escape') {
      setError(null)
    }
  }
  return (
    <form class="overlay cmdline" onSubmit={submit} data-testid="cmdline">
      {error && <div class="cmd-error" role="alert">{error}</div>}
      <label class="prompt" for="cmd">xflow</label>
      <input id="cmd" ref={p.inputRef} list="cmd-suggestions" value={text} autocomplete="off" spellcheck={false}
        placeholder="get cycles sw.bench=* --dry" onInput={(e) => { setText((e.target as HTMLInputElement).value); setError(null) }}
        onKeyDown={onKey} aria-label="xflow command" />
      <datalist id="cmd-suggestions">{p.suggestions.map((s) => <option value={s} />)}</datalist>
      <button type="submit" class="primary">Run</button>
    </form>
  )
}
