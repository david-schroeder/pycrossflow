# pycrossflow web UI

The optional browser front end of `xflow web`. It is built with Vite, Preact and
TypeScript. Small graphs are laid out with dagre, big ones with a faster layered layout of its own.

The build is committed into the Python package (`../pycrossflow/webui/`). Users therefore need
neither npm nor these sources: `xflow web` serves the built page together with the JSON API of
`pycrossflow/web.py`.

## Develop

```sh
npm install
xflow web --port 8765            # in a project, e.g. a copy of examples/cpu_sweep
npm run dev                      # Vite on http://localhost:5173, /api proxied to :8765
npm run build                    # type-check, then write ../pycrossflow/webui/ (commit it)
PYTHON=../../.venv/bin/python npm run e2e -- /tmp/shots   # browser checks + screenshots
```

`npm run e2e` copies `examples/cpu_sweep` into a temporary directory and builds part of it.
It then starts `xflow web` on a free port and uses Playwright to check:

- the graph, popovers, selection, details and logs;
- search and filters;
- the command line, the composer and actions;
- pane collapsing and resizing, and the theme toggle;
- a phone layout (iPhone 13) in light and dark mode, without horizontal scrolling or console errors.

## Speed

`npm run perf` checks that big graphs stay smooth. It writes two synthetic snapshots of 3000
artifacts with `scripts/synth.py`: a CPU sweep, and a graph as deep as it is wide, which puts
every node on screen when zoomed out. It then times loading, panning, zooming, hovering,
selecting, filtering, searching and a poll in the demo build. It fails if an interaction leaves
a gap of more than 100 ms between frames (`BUDGET=` changes that). For other sizes:

```sh
python scripts/synth.py 10000 dist-big/x/demo.json [--deep] && node e2e/perf.cjs dist-big/x
```

How the page stays fast with thousands of nodes:

- **Panning and zooming** set the graph's transform directly, without re-rendering. The nodes
  and edges re-render only when what they show changes: the nodes, labels, selection, filters,
  or the window drawn.
- **Only the window is drawn** for graphs over 300 nodes: the viewport plus 30% around it,
  redrawn once the view leaves it.
- **Zoomed out** (below 0.45, where text is unreadable), nodes and edges become one path per
  look (status, selected, faded), whatever their number. A click finds its node in the layout.
- **Layout** uses dagre up to 600 nodes plus edges, and the layered layout in `src/layout.ts`
  above that (10,000 nodes in about 0.1 s). The last few layouts are kept, so clearing a filter
  is instant.
- **Labels** count the node pairs they tell apart without visiting the pairs, and are cached per
  kind. **Search** builds its index only while you type.
- **Polls** are cheap: an unchanged state is an empty 304, a changed one is gzipped, and an
  unchanged response is dropped before parsing. The server plans in the background and never
  makes a request wait (see `App.state`); until its first plan, the stored artifacts show as
  `checking`.

## Demo build

`npm run build:demo` writes `dist-demo/`. It is a read-only copy of the page that reads
`demo/demo.json` instead of the API.

To make that snapshot, run this in a project after building some of it:

```sh
python webui/scripts/snapshot.py "get cycles sw.bench=* --dry" "do report"
```

Each argument is an `xflow` command that runs first, so its job shows in the demo. Paths
under the project root appear as `~/<project>`.

## Layout

| file | contents |
|---|---|
| `src/App.tsx` | the frame: header with status counts, the three panes (resizable and collapsible; tabs on phones), polling, theme, keyboard shortcuts |
| `src/Graph.tsx` | the SVG graph: drawn window, zoomed-out paths, pan/zoom/pinch, hover and tap popovers |
| `src/layout.ts` | dagre for small graphs, a layered layout for big ones |
| `src/FilterPanel.tsx` | search, status, kind, variant and param filters (Browse pane and phone sheet) |
| `src/LeftPane.tsx` | filters, watched requests, details of the selection, the project's declarations |
| `src/RightPane.tsx` | jobs with their output; a log viewer that follows running builds |
| `src/Composer.tsx` | the new-request sheet; it builds the exact `xflow` command line it runs |
| `src/CommandLine.tsx` | the command line at the bottom of the graph |
| `src/api.ts` | API types and client (demo mode included) |
| `src/util.ts` | statuses, labels, quoting, small helpers |
| `scripts/synth.py`, `e2e/perf.cjs` | synthetic big snapshots, and the speed check |
| `src/style.css` | tokens (light and dark), layout and components |

Keyboard: `/` searches, `:` focuses the command line, and Esc clears the selection.

## License

MIT, like pycrossflow ([LICENSE](../LICENSE)). The build bundles Preact and dagre (with
graphlib inlined), both MIT. `npm run build` writes their notices to
`../pycrossflow/webui/THIRD_PARTY_LICENSES.md`, which ships in the package beside the page.
The demo build gets the same file.
