"""Optional web UI: `xflow web` serves a single-page app and a small JSON API over a project.

The page is prebuilt into pycrossflow/webui/ (its source lives in webui/ and needs npm only to
rebuild it). This module uses the standard library only and is loaded only by `xflow web`; it
is not part of the core.

The graph it shows is every stored artifact (re-planned, so it shows as fresh, stale or
orphaned) plus the requests made from the UI ("watched" requests, kept in
<store>/web.json). Builds and actions run in background threads of the server process.
"""
from __future__ import annotations

import contextlib
import html
import io
import os
import json
import mimetypes
import re
import shlex
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote as _quote, urlparse

from . import cli
from .config import FlowError, say
from .engine import Engine, Node, _log
from .flow import Flow, load
from .rules import Artifact, Blocked, Infeasible, NotApplicable, Outcome, fields
from .store import Store

STATIC = Path(__file__).parent / "webui"
# seconds an idle page's polls reuse the last plan of the stored artifacts (see App.state)
REPLAN = 30
LOG_CHUNK = 256 * 1024


class Job:
    """A command started from the web UI: a build (`get`), an action (`do`) or a text command."""

    def __init__(self, n: int, line: str):
        self.n, self.line, self.status = n, line, "running"
        self.started, self.ended = time.time(), None
        self.engine: Engine | None = None
        self.output, self.error = "", ""
        self.action_log: Path | None = None

    def finish(self, status: str, output: str = "", error: str = "") -> None:
        """Mark the job done (or failed) with its text output."""
        self.status, self.output, self.error, self.ended = status, output, error, time.time()

    def json(self) -> dict[str, Any]:
        """The job as shown in the jobs pane."""
        counts: dict[str, int] = {}
        for n in list(self.engine.nodes.values()) if self.engine else []:
            if n.result is not None:
                counts[n.final()] = counts.get(n.final(), 0) + 1
        return {"n": self.n, "line": self.line, "status": self.status, "started": self.started,
                "ended": self.ended, "output": self.output, "error": self.error, "counts": counts,
                "log": self.action_log is not None}


class App:
    """The web UI's state: the project, watched requests and jobs."""

    def __init__(self, flow: Flow):
        self.flow, self.store = flow, Store(flow.root)
        self.lock = threading.RLock()
        self.jobs: list[Job] = []
        self.nodes: dict[str, Node] = {}
        self.orphans: dict[str, dict[str, Any]] = {}
        # the last plan of stored + watched nodes, with its key and time (see state())
        self.planned: tuple[Any, float, list[dict[str, Any]], dict[str, dict[str, list[Any]]], set[str]] | None = None
        self.watch_file = self.store.base / "web.json"
        try:
            self.requests: list[str] = json.loads(self.watch_file.read_text())["requests"]
        except (OSError, ValueError, KeyError):
            self.requests = []

    # ---- commands --------------------------------------------------------------------------

    def parse(self, line: str) -> Any:
        """Parse an `xflow` command line exactly like the CLI does."""
        err, out = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                return cli.parser().parse_args(shlex.split(line))
        except SystemExit:
            msg = err.getvalue().strip().splitlines() or out.getvalue().strip().splitlines()
            raise FlowError(msg[-1].removeprefix("xflow: ") if msg else f"cannot parse {line!r}") from None
        except ValueError as e:
            raise FlowError(f"cannot parse {line!r}: {e}") from None

    def command(self, line: str) -> dict[str, Any]:
        """Run one command line from the UI. Builds and actions start a background job."""
        line = line.strip().removeprefix("xflow ").strip()
        a = self.parse(line)
        if a.cmd == "web":
            raise FlowError("the web UI is already running")
        if a.cmd in ("ls", "show", "gc"):
            return self._text_command(line, a)
        target = self.flow.kind(a.kind) if a.cmd == "get" else self.flow.action_named(a.action)
        points, swept = self.flow.expand(cli.parse_assignments(self.flow.schema(), a.assign))
        if a.cmd == "do" and len(points) != 1:
            raise FlowError(f"an action takes one point, got {len(points)} (swept: {', '.join(swept)})")
        if a.dry or a.cmd == "get":
            self.watch(shlex.join(x for x in shlex.split(line) if x != "--dry"))
        if a.dry:
            return {"watched": True}
        job = self._new_job(line)
        run = self._run_get if a.cmd == "get" else self._run_do
        threading.Thread(target=run, args=(job, a, target, points, swept), daemon=True).start()
        return {"job": job.n}

    def _new_job(self, line: str) -> Job:
        with self.lock:
            job = Job(len(self.jobs) + 1, line)
            self.jobs.append(job)
            return job

    def _text_command(self, line: str, a: Any) -> dict[str, Any]:
        job, out = self._new_job(line), io.StringIO()
        try:
            with self.lock, contextlib.redirect_stdout(out):
                {"ls": cli.cmd_ls, "show": cli.cmd_show, "gc": cli.cmd_gc}[a.cmd](self.flow, a)
            job.finish("done", out.getvalue())
        except Exception as e:
            job.finish("failed", out.getvalue(), f"{type(e).__name__}: {e}")
        return {"job": job.n}

    def _engine(self, a: Any) -> Engine:
        force = [k for k in (a.force or "").split(",") if k]
        return Engine(self.flow, stale=a.stale, force=force, jobs=a.jobs)

    def _run_get(self, job: Job, a: Any, kind: Any, points: list, swept: list[str]) -> None:
        try:
            job.engine = eng = self._engine(a)
            rows = eng.run(kind, points)
            table = cli._table([[*swept, "status", "path"]] + [
                [cli._fmt(p.recipe()[k]) for k in swept] + [
                    cli._status(n, r, False), str(r.out) if isinstance(r, Artifact) else r.reason]
                for p, n, r in rows])
            bad = [n for n in eng.graph() if n.final() in ("failed", "blocked")] + [
                r for _, n, r in rows if n is None and r.status in ("failed", "blocked")]
            job.finish("failed" if bad else "done", table)
        except BaseException as e:   # SystemExit too: a job left "running" would keep the page busy
            job.finish("failed", error=f"{type(e).__name__}: {e}")

    def _run_do(self, job: Job, a: Any, action: Any, points: list, swept: list[str]) -> None:
        try:
            job.engine = eng = self._engine(a)
            run = eng.action(action, points[0])
            work = eng.store.work(action.name)
            job.action_log = work / "action.log"
            job.action_log.touch()
            token = _log.set(job.action_log)   # logged() and sh() in the action write here
            try:
                run(work)
            finally:
                _log.reset(token)
            job.finish("done", f"action {action.name} finished in {work}")
        except (NotApplicable, Infeasible, Blocked) as e:
            job.finish("failed", error=f"{e}; action {action.name} did not run")
        except BaseException as e:   # as in _run_get
            job.finish("failed", error=f"{type(e).__name__}: {e}\n{traceback.format_exc()}")

    def watch(self, line: str) -> None:
        """Keep a request's points in the graph (persisted in <store>/web.json)."""
        with self.lock:
            if line not in self.requests:
                self.requests.append(line)
                self._save()

    def unwatch(self, line: str) -> dict[str, Any]:
        """Drop a watched request."""
        with self.lock:
            if line in self.requests:
                self.requests.remove(line)
                self._save()
        return {}

    def _save(self) -> None:
        self.watch_file.parent.mkdir(parents=True, exist_ok=True)
        self.watch_file.write_text(json.dumps({"requests": self.requests}, indent=1))

    def clear(self) -> dict[str, Any]:
        """Forget finished jobs (and the failures they show in the graph)."""
        with self.lock:
            self.jobs = [j for j in self.jobs if j.status == "running"]
        return {}

    def reload(self) -> dict[str, Any]:
        """Re-import the project (after editing it); refused while jobs run."""
        with self.lock:
            if any(j.status == "running" for j in self.jobs):
                raise FlowError("jobs are running; reload when they have finished")
            self.flow = load(self.flow.root / "crossflow.py" if (self.flow.root / "crossflow.py").is_file()
                             else self.flow.root / "crossflow")
        return {}

    # ---- state -----------------------------------------------------------------------------

    def state(self, fresh: bool = False) -> dict[str, Any]:
        """Nodes (stored + watched), their statuses (live for running jobs), requests and jobs.

        Planning every stored artifact takes a while for thousands of them (about a second per
        2500 small ones), and the page polls. So the last plan is reused unless the requests, the
        job list or the project changed, it's older than REPLAN seconds while no job runs (so
        builds from a terminal and edited inputs show up), or `fresh` asks for a new one (the
        page's refresh button, and coming back to the page). While a job runs, its own engine
        gives the statuses that change."""
        with self.lock:
            busy = any(j.status == "running" for j in self.jobs)
            key = (id(self.flow), tuple(self.requests), tuple((j.n, j.status) for j in self.jobs))
            p = self.planned
            if fresh or not p or p[0] != key or (not busy and time.monotonic() - p[1] > REPLAN):
                self.planned = p = (key, time.monotonic(), *self._plan_all())
            _, _, requests, uses, stored = p
            live = self._live()
            nodes = [self._node(n, live.get(n.id), n.id in stored) for n in self.nodes.values()]
            nodes += [{"id": i, "kind": m["kind"], "point": m["point"], "status": "orphan",
                       "reason": "stored, but the current flow no longer produces it at its point",
                       "deps": [d["id"] for d in m["deps"]], "rule": m["rule"], "stored": True}
                      for i, m in self.orphans.items()]
            for n in nodes:
                n["uses"] = uses.get(n["id"], {})
            return {"project": {"root": str(self.flow.root), "name": self.flow.root.name,
                                "store": str(self.store.base)},
                    "nodes": nodes, "requests": requests,
                    "jobs": [j.json() for j in self.jobs][::-1],
                    "busy": busy}

    def _plan_all(self) -> tuple[list[dict[str, Any]], dict[str, dict[str, list[Any]]], set[str]]:
        """Plan the stored artifacts (dry) and the watched requests; sets nodes and orphans."""
        eng, stored = Engine(self.flow, dry=True), self._stored()
        by_kind: dict[Any, list] = {}
        for meta in stored.values():
            try:
                p = self.flow.schema().point(meta["point"])
                self.flow.schema().flatten(p)
                by_kind.setdefault(self.flow.kind(meta["kind"]), []).append(p)
            except Exception:
                pass   # its kind or keys no longer exist: shown as an orphan
        for kind, points in by_kind.items():
            eng.run(kind, points)
        requests = [self._plan_request(eng, line) for line in self.requests]
        self.nodes = {n.id: n for n in eng.graph()}
        self.orphans = {i: m for i, m in stored.items() if i not in self.nodes}
        return requests, self._uses(), set(stored)

    def _stored(self) -> dict[str, dict[str, Any]]:
        out = {}
        for latest in self.store.dir.glob("*/latest") if self.store.dir.exists() else []:
            try:
                fp = latest.read_text().strip()
                out[latest.parent.name] = json.loads((latest.parent / fp / "meta.json").read_text())
            except (OSError, ValueError):
                pass
        return out

    def _plan_request(self, eng: Engine, line: str) -> dict[str, Any]:
        r: dict[str, Any] = {"line": line, "nodes": [], "outcomes": {}, "error": ""}
        try:
            a = self.parse(line)
            points, _ = self.flow.expand(cli.parse_assignments(self.flow.schema(), a.assign))
            if a.cmd == "do":
                eng.action(self.flow.action_named(a.action), points[0])
                r["nodes"] = [d.id for d in eng.action_deps]
                return r
            for _, n, res in eng.run(a.kind, points):
                if n is not None:
                    r["nodes"].append(n.id)
                else:
                    r["outcomes"][res.status] = r["outcomes"].get(res.status, 0) + 1
                    r.setdefault("reason", res.reason)
        except (NotApplicable, Infeasible, Blocked) as e:
            r["error"] = str(e)
        except Exception as e:
            r["error"] = f"{type(e).__name__}: {e}"
        return r

    def _uses(self) -> dict[str, dict[str, list[Any]]]:
        """id -> {key: values} an artifact depends on, through its deps too: the config it read,
        the variant of each group whose fields it read, and the variant its rule's `when`
        selected (a read that ids don't track)."""
        direct: dict[str, dict[str, list[Any]]] = {}
        deps: dict[str, list[str]] = {}
        schema = self.flow.schema()
        for n in self.nodes.values():
            u = {k: [v] for k, v in n.reads.items()}
            groups = {k.split(".")[0] for k in n.reads if "." in k and k.split(".")[0] in schema.groups}
            groups |= {schema.root_key[w._xf_root] for w in n.rule.when
                       if isinstance(w, type) and getattr(w, "_xf_root", None) in schema.root_key}
            for g in groups:
                sel = schema.flatten(n.point).sel[g]
                if sel:
                    u.setdefault(g, [sel])
            direct[n.id], deps[n.id] = u, [d.id for d in n.deps]
        for i, m in self.orphans.items():
            direct[i] = {k: [v] for k, v in m.get("reads", {}).items()}
            deps[i] = [d["id"] for d in m.get("deps", [])]
        done: dict[str, dict[str, list[Any]]] = {}

        def total(i: str) -> dict[str, list[Any]]:
            if i not in done:
                out = {k: list(v) for k, v in direct.get(i, {}).items()}
                done[i] = out   # guards against (impossible) cycles
                for d in deps.get(i, []):
                    for k, vs in total(d).items():
                        cur = out.setdefault(k, [])
                        cur += [v for v in vs if v not in cur]
            return done[i]
        return {i: total(i) for i in direct}

    def _live(self) -> dict[str, tuple[str, str]]:
        """id -> (status, reason) from jobs: running work, and failures of finished jobs."""
        out: dict[str, tuple[str, str]] = {}
        for job in list(self.jobs):
            for n in list(job.engine.nodes.values()) if job.engine else []:
                r = n.result
                if job.status == "running" and r is None:
                    running = n.action == "build" and n.fp and (
                        self.store.dir / n.id / n.fp / "crossflow.log").exists()
                    out[n.id] = ("running" if running else "queued", "")
                elif isinstance(r, Outcome) and r.status in ("failed", "blocked"):
                    out[n.id] = (r.status, r.reason)
                elif job.status == "running" and isinstance(r, Artifact) and n.action == "build":
                    out[n.id] = ("built", "")
        return out

    def _node(self, n: Node, live: tuple[str, str] | None, stored: bool) -> dict[str, Any]:
        r = n.result
        status, reason = n.status or "missing", ""
        if isinstance(r, Outcome) and r.status != "pending":
            status, reason = r.status, r.reason
        if live:
            status, reason = live
        return {"id": n.id, "kind": n.kind._xf_kind, "point": n.point.recipe(), "status": status,
                "action": n.action, "reason": reason, "deps": [d.id for d in n.deps],
                "rule": n.rule.name, "sticky": n.rule.sticky, "stored": stored}

    def node(self, id: str) -> dict[str, Any]:
        """Everything known about one node: config reads, files, deps, the stored entry."""
        with self.lock:
            n, orphan = self.nodes.get(id), self.orphans.get(id)
        if n is None and orphan is None:
            raise FlowError(f"unknown node {id!r}; refresh the state first")
        entries, latest = sorted(self.store.complete(id)), self.store.latest(id)
        fp = n.chosen_fp if n is not None and n.chosen_fp in entries else latest
        meta: dict[str, Any] = {}
        if fp:
            with contextlib.suppress(OSError, ValueError):
                meta = json.loads((self.store.dir / id / fp / "meta.json").read_text())
        out: dict[str, Any] = {
            "id": id, "kind": meta.get("kind") or n.kind._xf_kind,  # type: ignore[union-attr]
            "rule": n.rule.name if n else meta.get("rule"), "fp": n.fp if n else None,
            "entry": fp, "entries": entries, "latest": latest,
            "out": str(self.store.dir / id / fp) if fp else None,
            "point": (n.point.recipe() if n else meta.get("point")),
            "reads": n.reads if n else meta.get("reads", {}),
            "globs": n.globs if n else meta.get("globs", []),
            "files": (n.file_hashes if n and n.file_hashes else meta.get("files", {})),
            "deps": [{"id": d.id, "kind": d.kind._xf_kind} for d in n.deps] if n else
                    [{"id": d["id"], "kind": d["kind"]} for d in meta.get("deps", [])],
            "built": {k: meta[k] for k in ("start", "seconds", "host", "pycrossflow") if k in meta},
            "fields": None, "paths": [], "infeasible": None, "log": self._log_path(id) is not None}
        kind = n.kind if n is not None else self.flow.kinds.get(meta.get("kind", ""))
        res = self.store.load(kind, id, fp) if fp and kind else None
        if isinstance(res, Artifact):
            out["fields"] = fields(res)
            out["paths"] = sorted(set(_paths(out["fields"])))   # which field values are paths
        elif isinstance(res, Outcome):
            out["infeasible"] = res.reason
        elif fp:   # the kind changed or is gone: show the stored fields as they are
            with contextlib.suppress(OSError, ValueError, KeyError):
                out["fields"] = json.loads((self.store.dir / id / fp / "result.json").read_text())["fields"]
        return out

    def file(self, path: str) -> Path:
        """A file or directory the UI may open: one inside the project or its store (`..` and
        all; symbolic links in there are followed, being the project's own)."""
        p = Path(os.path.normpath(Path(path) if Path(path).is_absolute() else self.flow.root / path))
        if not any(p.is_relative_to(os.path.normpath(r)) for r in (self.flow.root, self.store.base)):
            raise PermissionError(f"{path} is outside the project")
        if not p.exists():
            raise FileNotFoundError(f"{path} does not exist")
        return p

    def _log_path(self, id: str) -> Path | None:
        for job in reversed(list(self.jobs)):
            n = job.engine.nodes.get(id) if job.engine else None
            if n is None:
                continue
            if isinstance(n.result, Outcome) and n.result.status == "failed":
                m = re.search(r"\(see (.+)\)$", n.result.reason)
                if m:
                    return Path(m.group(1)) / "crossflow.log"
            if n.fp and (self.store.dir / id / n.fp / "crossflow.log").exists():
                return self.store.dir / id / n.fp / "crossflow.log"
        latest = self.store.latest(id)
        p = self.store.dir / id / latest / "crossflow.log" if latest else None
        return p if p and p.exists() else None

    def log(self, id: str | None, job: str | None, offset: int) -> dict[str, Any]:
        """A chunk of a node's crossflow.log or an action's log, from `offset`."""
        if job is not None:
            j = next((x for x in self.jobs if x.n == int(job)), None)
            path = j.action_log if j else None
            running = bool(j and j.status == "running")
        else:
            path = self._log_path(id or "")
            running = any(j.status == "running" and j.engine and id in j.engine.nodes for j in self.jobs)
        if path is None or not path.exists():
            return {"text": "", "offset": 0, "size": 0, "path": None, "running": running}
        size = path.stat().st_size
        offset = offset if 0 <= offset <= size else 0
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read(LOG_CHUNK)
        return {"text": data.decode(errors="replace"), "offset": offset + len(data), "size": size,
                "path": str(path), "running": running}


# ---- HTTP ------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    """Static files from STATIC, JSON API under /api/."""

    app: App

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, code: int, body: bytes, ctype: str, sandbox: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if sandbox:
            self.send_header("Content-Security-Policy", "sandbox")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _api(self, fn: Callable[[], Any]) -> None:
        try:
            code, data = 200, fn()
        except (FlowError, NotApplicable, Infeasible, KeyError, ValueError) as e:
            code, data = 400, {"error": str(e).strip("'\"")}
        except Exception as e:
            traceback.print_exc()
            code, data = 500, {"error": f"{type(e).__name__}: {e}"}
        self._send(code, json.dumps(data, default=str).encode(), "application/json")

    def _file(self, path: str) -> None:
        """A project file in a browser tab: text as plain text, other types as the browser
        shows them, directories as a list of links. HTML, SVG and XML are sandboxed (no scripts,
        no access to the API), since a project's pages are not the UI's."""
        try:
            p = self.app.file(path)
        except PermissionError as e:
            return self._send(403, str(e).encode(), "text/plain; charset=utf-8")
        except (FileNotFoundError, OSError) as e:
            return self._send(404, str(e).encode(), "text/plain; charset=utf-8")
        if p.is_dir():
            link = lambda q, name: f'<li><a href="?path={html.escape(_quote(str(q)))}">{html.escape(name)}</a></li>'
            items = [link(c, c.name + ("/" if c.is_dir() else "")) for c in sorted(p.iterdir(), key=lambda c: (not c.is_dir(), c.name))]
            up = [link(p.parent, "../")] if p != self.app.flow.root else []
            body = (f"<!doctype html><meta charset=utf-8><title>{html.escape(p.name)}/</title>"
                    f"<style>body{{font:14px ui-monospace,monospace;margin:24px}}li{{margin:3px 0}}</style>"
                    f"<h3>{html.escape(str(p))}</h3><ul>{''.join(up + items) or '<li>empty</li>'}</ul>")
            return self._send(200, body.encode(), "text/html; charset=utf-8", sandbox=True)
        ctype = mimetypes.guess_type(p.name)[0]
        with p.open("rb") as f:
            head = f.read(8192)
        textual = b"\0" not in head and _utf8(head)
        if ctype is None or (ctype.startswith("text/") and ctype not in ("text/html", "text/css")) or \
                ctype in ("application/json", "application/xml", "application/x-sh") and textual:
            ctype = "text/plain; charset=utf-8" if textual else "application/octet-stream"
        elif ctype == "text/html":
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(p.stat().st_size))
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{_quote(p.name)}")
        if ctype.split(";")[0] in ("text/html", "image/svg+xml", "application/xhtml+xml", "application/xml", "text/xml"):
            self.send_header("Content-Security-Policy", "sandbox")   # active content: no scripts
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with p.open("rb") as f:
            while chunk := f.read(1 << 16):
                self.wfile.write(chunk)

    def do_GET(self) -> None:
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        app = self.app
        routes: dict[str, Callable[[], Any]] = {
            "/api/describe": app.flow.describe,
            "/api/state": lambda: app.state(fresh=q.get("fresh") == "1"),
            "/api/node": lambda: app.node(q["id"]),
            "/api/log": lambda: app.log(q.get("id"), q.get("job"), int(q.get("offset", "0"))),
        }
        if u.path == "/api/file":
            return self._file(q.get("path", ""))
        if u.path in routes:
            return self._api(routes[u.path])
        if u.path.startswith("/api/"):
            return self._send(404, b'{"error": "no such endpoint"}', "application/json")
        rel = u.path.lstrip("/") or "index.html"
        f = (STATIC / rel).resolve()
        if not f.is_relative_to(STATIC.resolve()) or not f.is_file():
            if not (STATIC / "index.html").is_file():
                return self._send(503, b"The web UI is not built: run `npm install && npm run build` "
                                       b"in webui/.", "text/plain")
            return self._send(404, b"not found", "text/plain")
        self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")

    def do_POST(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        app = self.app
        routes: dict[str, Callable[[], Any]] = {
            "/api/command": lambda: app.command(str(body["line"])),
            "/api/unwatch": lambda: app.unwatch(str(body["line"])),
            "/api/clear": app.clear,
            "/api/reload": app.reload,
        }
        if self.path in routes:
            return self._api(routes[self.path])
        self._send(404, b'{"error": "no such endpoint"}', "application/json")


def _paths(v: Any) -> list[str]:
    """The paths in a field value (Path, list[Path], dict[str, Path], nested)."""
    if isinstance(v, Path):
        return [str(v)]
    if isinstance(v, (list, tuple)):
        return [p for x in v for p in _paths(x)]
    if isinstance(v, dict):
        return [p for x in v.values() for p in _paths(x)]
    return []


def _utf8(b: bytes) -> bool:
    try:
        b.decode()
        return True
    except UnicodeDecodeError as e:   # cut off mid-character at the end of the sample is fine
        return e.start >= len(b) - 3


def server(flow: Flow, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """An HTTP server for the web UI of `flow` (not yet serving)."""
    handler = type("BoundHandler", (Handler,), {"app": App(flow)})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def serve(flow: Flow, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False) -> None:
    """Serve the web UI until interrupted."""
    srv = server(flow, host, port)
    url = f"http://{host}:{srv.server_address[1]}/"
    say(f"pycrossflow web UI: {url}  (Ctrl+C to stop)")
    if host not in ("127.0.0.1", "localhost", "::1"):
        say("warning: the web UI can run any rule of this project; serve it to trusted networks only")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
