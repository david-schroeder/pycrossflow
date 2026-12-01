# pycrossflow web UI

The optional browser front end of `xflow web`. It is built with Vite, Preact and
TypeScript, and lays out the graph with dagre.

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
| `src/Graph.tsx` | dagre layout, the SVG graph, pan/zoom/pinch, hover and tap popovers |
| `src/LeftPane.tsx` | search, filters, watched requests, details of the selection, the project's declarations |
| `src/RightPane.tsx` | jobs with their output; a log viewer that follows running builds |
| `src/Composer.tsx` | the new-request sheet; it builds the exact `xflow` command line it runs |
| `src/CommandLine.tsx` | the command line at the bottom of the graph |
| `src/api.ts` | API types and client (demo mode included) |
| `src/util.ts` | statuses, labels, quoting, small helpers |
| `src/style.css` | tokens (light and dark), layout and components |

Keyboard: `/` searches, `:` focuses the command line, and Esc clears the selection.
