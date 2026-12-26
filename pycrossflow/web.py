"""Optional web UI: `xflow web` serves a single-page app and a small JSON API over a project.

The page is prebuilt into pycrossflow/webui/ (its source lives in webui/ and needs npm only to
rebuild it). This module uses the standard library only and is loaded only by `xflow web`; it
is not part of the core.

The graph it shows is every stored artifact (re-planned, so it shows as fresh, outdated, stale or
orphaned) plus the requests made from the UI ("watched" requests, kept in
<store>/web.json). Builds and actions run in background threads of the server process.
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import html
import io
import json
import mimetypes
import os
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
from .engine import Engine, Node, _log, route_output
from .flow import Flow, load
from .rules import Artifact, Blocked, Infeasible, NotApplicable, Outcome, fields, missing_fields
from .store import Store

STATIC = Path(__file__).parent / "webui"
# seconds between checks for changed store entries and input files while an idle page polls
# (at least 20 times what the last check took; see App.state)
CHECK = 10
LOG_CHUNK = 256 * 1024


class Job:
    """A command started from the web UI: a build (`get`), an action (`do`) or a text command."""

    def __init__(self, n: int, line: str):
        self.n, self.line, self.status = n, line, "running"
        self.started, self.ended = time.time(), None
        self.engine: Engine | None = None
        self.output, self.error = "", ""
        self.action_log: Path | None = None
        self.result: dict[str, Any] | None = None   # structured, for the jobs pane (see _result)

    def tell(self, msg: str) -> None:
        """Show a message about other machines (share/) while the job runs."""
        say(msg)   # and in the server's terminal, like what is built here
        self.output += msg + "\n"

    def finish(self, status: str, output: str = "", error: str = "", result: dict[str, Any] | None = None) -> None:
        """Mark the job done (or failed) with its text output and structured result."""
        self.result = result
        self.status, self.output, self.error, self.ended = status, output, error, time.time()

    def json(self) -> dict[str, Any]:
        """The job as shown in the jobs pane."""
        counts: dict[str, int] = {}
        for n in list(self.engine.nodes.values()) if self.engine else []:
            if n.result is not None:
                counts[n.final()] = counts.get(n.final(), 0) + 1
        return {"n": self.n, "line": self.line, "status": self.status, "started": self.started,
                "ended": self.ended, "output": self.output, "error": self.error, "counts": counts,
                "log": self.action_log is not None, "result": self.result}


class Plan:
    """A plan of the stored artifacts and the watched requests, made in the background, with
    what it read (to tell when it's out of date) and the nodes as the page gets them (`json`)."""

    def __init__(self, flow: Flow, engine: Engine, roots: list[Node], lines: tuple[str, ...],
                 requests: list[dict[str, Any]], nodes: dict[str, Node], orphans: dict[str, dict[str, Any]],
                 json: list[dict[str, Any]], stored: dict[str, dict[str, Any]], started: float,
                 store_sig: dict[str, int], files: dict[str, tuple[int, int] | None]):
        self.flow, self.engine, self.roots, self.lines, self.requests = flow, engine, roots, lines, requests
        self.nodes, self.orphans, self.json, self.stored = nodes, orphans, json, stored
        self.started, self.store_sig, self.files = started, store_sig, files


def _stat_all(paths: Any) -> dict[str, tuple[int, int] | None]:
    """path -> (size, mtime), or None if it's gone."""
    out: dict[str, tuple[int, int] | None] = {}
    for f in paths:
        try:
            st = os.stat(f)
            out[f] = (st.st_size, st.st_mtime_ns)
        except OSError:
            out[f] = None
    return out


def _request(line: str) -> str:
    """A command line without what says how, or on which machine, to build it: what to watch."""
    out: list[str] = []
    words = iter(shlex.split(line))
    for w in words:
        if w in ("--workers", "--on", "--hub"):
            next(words, None)
        elif w not in ("--dry", "--detach") and not w.startswith(("--workers=", "--on=", "--hub=")):
            out.append(w)
    return shlex.join(out)


def _table(rows: list[list[str]]) -> str:
    """Rows as aligned text, for a job's text output."""
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in rows)


class App:
    """The web UI's state: the project, watched requests and jobs."""

    def __init__(self, flow: Flow):
        self.flow, self.store = flow, Store(flow.root)
        self.lock = threading.RLock()
        self.jobs: list[Job] = []
        self.nodes: dict[str, Node] = {}                  # of the current plan (for node())
        self.orphans: dict[str, dict[str, Any]] = {}
        # background planning (see state()): the last plan, what the planner is asked for and is
        # making, the store as read before the first plan, and stored meta.json cached by mtime
        self.plan: Plan | None = None
        self.planner: threading.Thread | None = None
        self.wanted: str | None = None
        self.making: dict[str, Any] | None = None
        self.quick: list[dict[str, Any]] = []
        self.metas: dict[str, tuple[int, dict[str, Any]]] = {}
        self.checked, self.check_took, self.plan_error = time.monotonic(), 0.0, ""
        self.sync = False   # tests: state() waits for the planner
        self.output_lock = threading.Lock()   # redirect_stdout is process-wide: one capture at a time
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
                return cli.rebuild_option(cli.parser().parse_args(shlex.split(line)))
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
        if a.cmd == "show":   # plans, which can take a while: a job of its own
            job = self._new_job(line)
            threading.Thread(target=self._run_show, args=(job, a), daemon=True).start()
            return {"job": job.n}
        if a.cmd == "runs" and a.log:
            raise FlowError("--log goes on until the run ends; give this command in a terminal")
        if a.cmd in ("ls", "check", "gc", "runs"):
            job = self._new_job(line)
            # reads every result, or asks other machines, which can take a while
            if a.cmd in ("check", "runs") or a.cmd == "gc" and (a.on or a.hub):
                threading.Thread(target=self._run_text, args=(job, a), daemon=True).start()
            else:
                self._run_text(job, a)
            return {"job": job.n}
        target = self.flow.kind(a.kind) if a.cmd == "get" else self.flow.action_named(a.action)
        points, swept = self.flow.expand(cli.parse_assignments(self.flow.schema(), a.assign))
        if a.cmd == "do" and len(points) != 1:
            raise FlowError(f"an action takes one point, got {len(points)} (swept: {', '.join(swept)})")
        if a.dry or a.cmd == "get":
            self.watch(_request(line))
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

    def _run_text(self, job: Job, a: Any) -> None:
        """Run a command whose result is the text the CLI prints."""
        out = io.StringIO()
        try:
            with self.output_lock, contextlib.redirect_stdout(out):
                {"ls": cli.cmd_ls, "check": cli.cmd_check, "gc": cli.cmd_gc, "runs": cli.cmd_runs}[a.cmd](self.flow, a)
            job.finish("done", out.getvalue())
        except Exception as e:
            job.finish("failed", out.getvalue(), f"{type(e).__name__}: {e}")

    def _engine(self, a: Any, job: Job) -> Engine:
        source = cli._source(self.flow, a)
        if source:
            source.tell = job.tell
        return Engine(self.flow, **cli._policy(a), jobs=a.jobs, source=source)

    def _run_get(self, job: Job, a: Any, kind: Any, points: list, swept: list[str]) -> None:
        try:
            job.engine = eng = self._engine(a, job)
            rows = eng.run(kind, points)
            table = _table([[*swept, "status", "path"]] + [
                [cli._fmt(p.recipe()[k]) for k in swept] + [
                    cli._status(n, r, False), str(r.out) if isinstance(r, Artifact) else r.reason]
                for p, n, r in rows])
            bad = [n for n in eng.graph() if n.final() in ("failed", "blocked")] + [
                r for _, n, r in rows if n is None and r.status in ("failed", "blocked")]
            job.finish("failed" if bad else "done", table, result=_result("get", kind, swept, rows))
        except BaseException as e:   # SystemExit too: a job left "running" would keep the page busy
            job.finish("failed", error=f"{type(e).__name__}: {e}")

    def _run_show(self, job: Job, a: Any) -> None:
        """`show`: what `xflow show` prints, and the same as rows (planned, nothing built)."""
        try:
            kind = self.flow.kind(a.kind)
            points, swept = self.flow.expand(cli.parse_assignments(self.flow.schema(), a.assign))
            rows = Engine(self.flow, dry=True).run(kind, points)
            out = io.StringIO()
            with self.output_lock, contextlib.redirect_stdout(out):
                cli.cmd_show(self.flow, a)
            job.finish("done", out.getvalue(), result=_result("show", kind, swept, rows))
        except BaseException as e:   # as in _run_get
            job.finish("failed", error=f"{type(e).__name__}: {e}")

    def _run_do(self, job: Job, a: Any, action: Any, points: list, swept: list[str]) -> None:
        try:
            job.engine = eng = self._engine(a, job)
            run = eng.action(action, points[0])
            work = eng.store.work(action.name)
            job.action_log = work / "action.log"
            job.action_log.touch()
            route_output()
            token = _log.set(job.action_log)   # print(), logged() and sh() in the action write here
            try:
                run(work)
            finally:
                _log.reset(token)
            job.finish("done", f"action {action.name} finished in {work}", result={
                "type": "do", "action": action.name, "point": points[0].recipe(), "work": str(work),
                "deps": [{"id": d.id, "kind": d.kind._xf_kind, "status": d.final()} for d in eng.action_deps]})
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
    #
    # Planning every stored artifact can take long (thousands of them, globbing big source trees),
    # so it never happens on a request, nor under the lock: a planner thread makes Plans in the
    # background, and state() answers at once from the last one. Before the first, it answers
    # from the store alone, with every artifact "checking". The planner re-plans when something
    # changed: the requests (planned on the last plan's engine, so only new nodes cost anything),
    # a job finished, the project was reloaded, the page asked (refresh), or the store or an input
    # file changed (checked by stat every CHECK seconds while an idle page polls).

    def state(self, fresh: bool = False) -> dict[str, Any]:
        """Nodes (stored + watched), their statuses (live for running jobs), requests and jobs."""
        with self.lock:
            self._schedule(fresh)
            planner = self.planner
        if self.sync and planner is not None:   # tests: wait for the plan
            planner.join()
        with self.lock:
            p, live = self.plan, self._live()
            if p is not None:
                nodes = [d if d["id"] not in live else {**d, "status": live[d["id"]][0], "reason": live[d["id"]][1]}
                         for d in p.json]
            else:
                nodes = list(self.quick)
            return {"project": {"root": str(self.flow.root), "name": self.flow.root.name,
                                "store": str(self.store.base)},
                    "nodes": nodes, "requests": p.requests if p else [],
                    "jobs": [j.json() for j in self.jobs][::-1],
                    "busy": any(j.status == "running" for j in self.jobs),
                    "planning": self.planner is not None, "plan_error": self.plan_error}

    def _schedule(self, fresh: bool) -> None:
        """Ask the planner for what the current state needs (lock held)."""
        busy = any(j.status == "running" for j in self.jobs)
        ended = max((j.ended or 0 for j in self.jobs), default=0)
        p, m, lines = self.plan, self.making, tuple(self.requests)
        full = m if m and m["what"] == "full" else None   # a full plan on its way counts as made
        flow, started = (full["flow"], full["started"]) if full else (p.flow, p.started) if p else (None, -1.0)
        if flow is not self.flow or ended > started or fresh and not full:
            self._want("full")
        elif p and p.lines != lines and not (m and m["lines"] == lines):
            self._want("requests")
        elif p and not m and not busy and time.monotonic() - self.checked > max(CHECK, 20 * self.check_took):
            self.checked = time.monotonic()
            self._want("check")

    def _want(self, what: str) -> None:
        rank = {"check": 0, "requests": 1, "full": 2}
        if self.wanted is None or rank[what] > rank[self.wanted]:
            self.wanted = what
        if self.planner is None:
            self.planner = threading.Thread(target=self._planner, name="xflow-web-planner", daemon=True)
            self.planner.start()

    def _planner(self) -> None:
        while True:
            with self.lock:
                what, self.wanted = self.wanted, None
                if what is None:
                    self.planner = self.making = None
                    return
                flow, lines, p = self.flow, tuple(self.requests), self.plan
                self.making = {"what": what, "flow": flow, "lines": lines, "started": time.time()}
            try:
                if what == "check":
                    t0 = time.monotonic()
                    changed = self._changed(p)
                    self.check_took = time.monotonic() - t0
                    if not changed:
                        continue
                    what = self.making["what"] = "full"
                if what == "requests" and p is not None and p.flow is flow:
                    new = self._finish_plan(flow, p.engine, p.roots, lines, p.stored, p.started, p.store_sig)
                else:
                    new = self._plan_full(flow, lines, self.making["started"])
                with self.lock:
                    if self.flow is flow:
                        self.plan, self.plan_error = new, ""
                        self.nodes, self.orphans = new.nodes, new.orphans
                        self.checked = time.monotonic()
            except Exception as e:
                traceback.print_exc()
                with self.lock:
                    self.plan_error = f"planning failed: {type(e).__name__}: {e}"

    def _plan_full(self, flow: Flow, lines: tuple[str, ...], started: float) -> Plan:
        """Plan the stored artifacts (dry) and the watched requests."""
        store_sig = self._store_sig()
        stored = self._stored(store_sig)
        if self.plan is None:   # until the first plan: the store as it is, "checking"
            uses = self._uses(flow, {}, stored)
            quick = [{"id": i, "kind": m["kind"], "point": m["point"], "status": "checking",
                      "reason": "stored; checking whether it is up to date", "deps": [d["id"] for d in m["deps"]],
                      "rule": m["rule"], "stored": True, "uses": uses.get(i, {})} for i, m in stored.items()]
            with self.lock:
                self.quick, self.orphans = quick, stored   # orphans: node() can show their details
        eng, by_kind, roots = Engine(flow, dry=True), {}, []
        for meta in stored.values():
            try:
                p = flow.schema().point(meta["point"])
                flow.schema().flatten(p)
                by_kind.setdefault(flow.kind(meta["kind"]), []).append(p)
            except Exception:
                pass   # its kind or keys no longer exist: shown as an orphan
        for kind, points in by_kind.items():
            roots += [n for _, n, _ in eng.run(kind, points) if n is not None]
        return self._finish_plan(flow, eng, roots, lines, stored, started, store_sig)

    def _finish_plan(self, flow: Flow, eng: Engine, roots: list[Node], lines: tuple[str, ...],
                     stored: dict[str, dict[str, Any]], started: float, store_sig: dict[str, int]) -> Plan:
        """Plan the requests on `eng` (which has planned the stored artifacts) and make a Plan."""
        requests = [self._plan_request(flow, eng, line) for line in lines]
        want = list(roots) + [eng.nodes[i] for r in requests for i in r["nodes"] if i in eng.nodes]
        nodes: dict[str, Node] = {}

        def visit(n: Node) -> None:
            if n.id not in nodes:
                for d in n.deps:
                    visit(d)
                nodes[n.id] = n
        for n in want:
            visit(n)
        orphans = {i: m for i, m in stored.items() if i not in nodes}
        uses = self._uses(flow, nodes, orphans)
        js = [self._node(n, None, n.id in stored) for n in nodes.values()]
        js += [{"id": i, "kind": m["kind"], "point": m["point"], "status": "orphan",
                "reason": "stored, but the current flow no longer produces it at its point",
                "deps": [d["id"] for d in m["deps"]], "rule": m["rule"], "stored": True}
               for i, m in orphans.items()]
        for d in js:
            d["uses"] = uses.get(d["id"], {})
        paths = {str(x) for n in nodes.values() for x in n.paths}
        return Plan(flow, eng, roots, lines, requests, nodes, orphans, js, stored, started, store_sig,
                    _stat_all(paths | {os.path.dirname(x) for x in paths}))

    def _changed(self, p: Plan) -> bool:
        """Did the store or an input file (or a directory holding one) change since `p`?"""
        return self._store_sig() != p.store_sig or _stat_all(p.files) != p.files

    def _store_sig(self) -> dict[str, int]:
        """Stored artifact id -> mtime of its `latest` file (rewritten by every build)."""
        out: dict[str, int] = {}
        with contextlib.suppress(OSError), os.scandir(self.store.dir) as it:
            for e in it:
                with contextlib.suppress(OSError):
                    out[e.name] = os.stat(os.path.join(e.path, "latest")).st_mtime_ns
        return out

    def _stored(self, sig: dict[str, int]) -> dict[str, dict[str, Any]]:
        """Stored artifact id -> what the UI needs of its latest meta.json, read again only when
        its `latest` changed (meta.json lists every input file's hash: it can be big)."""
        out = {}
        for i, mtime in sig.items():
            c = self.metas.get(i)
            if c is None or c[0] != mtime:
                try:
                    d = self.store.dir / i
                    m = json.loads((d / (d / "latest").read_text().strip() / "meta.json").read_text())
                    c = self.metas[i] = (mtime, {"kind": m["kind"], "point": m["point"], "rule": m["rule"],
                                                 "reads": m.get("reads", {}),
                                                 "deps": [{"id": x["id"], "kind": x["kind"]} for x in m.get("deps", [])]})
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            out[i] = c[1]
        return out

    def _plan_request(self, flow: Flow, eng: Engine, line: str) -> dict[str, Any]:
        r: dict[str, Any] = {"line": line, "nodes": [], "outcomes": {}, "error": ""}
        try:
            a = self.parse(line)
            points, _ = flow.expand(cli.parse_assignments(flow.schema(), a.assign))
            if a.cmd == "do":
                eng.action(flow.action_named(a.action), points[0])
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

    @staticmethod
    def _uses(flow: Flow, nodes: dict[str, Node], orphans: dict[str, dict[str, Any]]) -> dict[str, dict[str, list[Any]]]:
        """id -> {key: values} an artifact depends on, through its deps too: the config it read,
        the variant of each group whose fields it read, and the variant its rule's `when`
        selected (a read that ids don't track). Stored-only artifacts: their recorded reads."""
        direct: dict[str, dict[str, list[Any]]] = {}
        deps: dict[str, list[str]] = {}
        schema = flow.schema()
        for n in nodes.values():
            u = {k: [v] for k, v in n.reads.items()}
            groups = {k.split(".")[0] for k in n.reads if "." in k and k.split(".")[0] in schema.groups}
            groups |= {schema.root_key[w._xf_root] for w in n.rule.when
                       if isinstance(w, type) and getattr(w, "_xf_root", None) in schema.root_key}
            for g in groups:
                sel = schema.flatten(n.point).sel[g]
                if sel:
                    u.setdefault(g, [sel])
            direct[n.id], deps[n.id] = u, [d.id for d in n.deps]
        for i, m in orphans.items():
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
        """id -> (status, reason) from jobs: running work, what they built (until the next plan),
        and failures of finished jobs."""
        out: dict[str, tuple[str, str]] = {}
        for job in list(self.jobs):
            for n in list(job.engine.nodes.values()) if job.engine else []:
                r = n.result
                if job.status == "running" and r is None and n.action != "skip":   # skipped: nothing needs it
                    running = n.action == "build" and n.fp and (
                        self.store.dir / n.id / n.fp / "crossflow.log").exists()
                    out[n.id] = ("running" if running else "queued", "")
                elif isinstance(r, Outcome) and r.status in ("failed", "blocked"):
                    out[n.id] = (r.status, r.reason)
                elif isinstance(r, Artifact) and n.action == "build" and (
                        job.status == "running" or self.plan is None or (job.ended or 0) > self.plan.started):
                    out[n.id] = ("built", "")   # until a plan made after the job sees it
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
            "fields": None, "absent": [], "paths": [], "infeasible": None, "log": self._log_path(id) is not None}
        kind = n.kind if n is not None else self.flow.kinds.get(meta.get("kind", ""))
        res = self.store.load(kind, id, fp) if fp and kind else None
        if isinstance(res, Artifact):
            out["fields"], out["absent"] = fields(res), missing_fields(res)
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

    def _api(self, fn: Callable[[], Any], etag: bool = False) -> None:
        """Answer with fn()'s JSON, gzipped if the browser takes it. With `etag` (the state, polled
        and megabytes for big projects), an unchanged answer is an empty 304."""
        try:
            code, data = 200, fn()
        except (FlowError, NotApplicable, Infeasible, KeyError, ValueError) as e:
            code, data = 400, {"error": str(e).strip("'\"")}
        except Exception as e:
            traceback.print_exc()
            code, data = 500, {"error": f"{type(e).__name__}: {e}"}
        body = json.dumps(data, default=str).encode()
        tag = f'"{hashlib.sha1(body).hexdigest()[:20]}"' if etag and code == 200 else None
        if tag and self.headers.get("If-None-Match") == tag:
            self.send_response(304)
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-cache")
            return self.end_headers()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if len(body) > 256 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, 3)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache" if tag else "no-store")   # no-cache: revalidate
        if tag:
            self.send_header("ETag", tag)
        self.end_headers()
        self.wfile.write(body)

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
            return self._api(routes[u.path], etag=u.path == "/api/state")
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


def _result(cmd: str, kind: Any, swept: list[str], rows: list) -> dict[str, Any]:
    """A `get` or `show` as rows for the jobs pane: per point its node, status, reason, output
    and fields (long lists shortened), so the page can show results and find them in the graph."""
    out = []
    for p, n, r in rows:
        row: dict[str, Any] = {"point": p.recipe(), "id": n.id if n else None, "kind": kind._xf_kind}
        if n is None or isinstance(r, Outcome) and r.status != "pending":
            row.update(status=r.status, reason=r.reason)
        elif cmd == "show":
            row.update(status=n.status or "missing", action=n.action, fp=n.fp, reads=n.reads,
                       reason="would be built" if n.action == "build" else "")
        else:
            row.update(status=n.final(), reason="")
        if isinstance(r, Artifact):
            brief = {k: _brief(v) for k, v in fields(r).items()}
            row.update(out=str(r.out), fields=brief, paths=sorted(set(_paths(brief))))
        out.append(row)
    return {"type": cmd, "kind": kind._xf_kind, "swept": swept, "rows": out}


def _brief(v: Any, n: int = 8) -> Any:
    """A field value for a results table: lists and dicts cut to `n` entries (a file list can
    hold thousands)."""
    if isinstance(v, (list, tuple)):
        return [_brief(x) for x in v[:n]] + ([f"… {len(v) - n} more"] if len(v) > n else [])
    if isinstance(v, dict):
        items = list(v.items())
        return {**{k: _brief(x) for k, x in items[:n]}, **({"…": f"{len(items) - n} more"} if len(items) > n else {})}
    return v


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
