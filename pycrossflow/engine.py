"""Planning, ids and fps, freshness policy, the resource-aware executor and `sh()`."""
from __future__ import annotations

import contextlib
import contextvars
import glob
import hashlib
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Literal, NamedTuple, overload

from .config import FlowError, H, Point, assignments, canon, say, suggest, warn
from .rules import (Artifact, Blocked, CommandFailed, Ctx, Infeasible, MissingField, NotApplicable, Outcome,
                    Pending, fields, missing_fields, path_order)
from .store import Store

_log: contextvars.ContextVar[Path | None] = contextvars.ContextVar("crossflow_log", default=None)


class _Where(NamedTuple):
    """Where the running build or action writes, and the directories paths are relative to."""
    out: Path
    root: Path
    store: Path

    @property
    def env(self) -> dict[str, str]:
        """The variables tools get, for file formats that expand them."""
        return {"XFLOW_ROOT": str(self.root), "XFLOW_STORE": str(self.store)}


_where: contextvars.ContextVar[_Where | None] = contextvars.ContextVar("crossflow_where", default=None)
_hashes: dict[tuple[str, int, int], str] = {}


@overload
def sh(cmd: Iterable[str | os.PathLike], *, cwd: str | os.PathLike | None = None,
       env: dict[str, str] | None = None, capture: Literal[True]) -> str: ...
@overload
def sh(cmd: Iterable[str | os.PathLike], *, cwd: str | os.PathLike | None = None,
       env: dict[str, str] | None = None, capture: Literal[False] = False) -> None: ...
@overload
def sh(cmd: Iterable[str | os.PathLike], *, cwd: str | os.PathLike | None = None,
       env: dict[str, str] | None = None, capture: bool = False) -> str | None: ...
def sh(cmd: Iterable[str | os.PathLike], *, cwd: str | os.PathLike | None = None,
       env: dict[str, str] | None = None, capture: bool = False) -> str | None:
    """Run a command; tee it and its output into the current job's crossflow.log.

    `env` is added to the inherited environment, as are `XFLOW_ROOT` (the project) and
    `XFLOW_STORE` (the directory holding `<id>/<fp>/`) in a build or action. Returns stdout if
    `capture`; raises `CommandFailed` on a nonzero exit.
    """
    args = [os.fspath(a) for a in cmd]
    logp, where = _log.get(), _where.get()
    env = {**(where.env if where else {}), **(env or {})}
    log = open(logp, "a") if logp else None
    try:
        if log:
            log.write(f"$ {shlex.join(args)}\n")
            log.flush()
        p = subprocess.run(args, cwd=cwd, env={**os.environ, **env} if env else None, text=True,
                           stdout=subprocess.PIPE if capture else log, stderr=log)
        if log and capture:
            log.write(p.stdout)
    finally:
        if log:
            log.close()
    if p.returncode:
        raise CommandFailed(f"exit code {p.returncode}: {shlex.join(args)}"
                            + (f" (log: {logp})" if logp else ""), p.returncode, p.stdout)
    return p.stdout if capture else None


def rel(path: str | os.PathLike[str], start: str | os.PathLike[str] | None = None) -> str:
    """`path` relative to the running job's out dir, for what a build writes: file lists, scripts,
    links. Every store has an entry at the same place, so such a path stays valid when the
    result is used on another machine or in another checkout.

    `start`: relative to this directory instead, such as the one a tool runs in. Only paths into
    the project or the store become relative; others (`/opt/...`, `/nix/store/...`) are returned
    as they are. In an action, the out dir is its work dir.
    """
    where = _where.get()
    if where is None:
        raise FlowError("rel() needs a running build or action: call it in run, not while planning")
    for p in (path, *([start] if start is not None else [])):
        if not os.path.isabs(p):
            raise FlowError(f"rel() takes absolute paths, got {os.fspath(p)!r}")
    # as given, else as it really is: a project reached through a symlink, say
    for p in (os.path.normpath(path), os.path.realpath(path)):
        if any(Path(p).is_relative_to(d) for d in (where.root, where.store)):
            return os.path.relpath(p, os.path.realpath(where.out if start is None else start))
    return os.fspath(path)


def job_log() -> Path | None:
    """The current job's crossflow.log, or None outside a job."""
    return _log.get()


def logged(cmd: Iterable[str | os.PathLike]) -> list[str]:
    """Wrap a command line so that, inside a job, its stdout and stderr go to the job's log.

    For launchers that don't use `sh()`, such as notcl's `TclTool.cmdline()`. In a build or
    action it also sets the variables `sh()` does. Elsewhere the command is returned unchanged.
    """
    args, logp, where = [os.fspath(a) for a in cmd], _log.get(), _where.get()
    if logp:
        args = ["sh", "-c", 'f=$1; shift; exec "$@" >>"$f" 2>&1', "sh", str(logp), *args]
    return ["env", *(f"{k}={v}" for k, v in where.env.items()), *args] if where else args


class _JobOutput:
    """What `sys.stdout` and `sys.stderr` become once a job has run: inside a job, what Python
    code prints goes to the job's log; elsewhere it goes to the stream this wraps
    (`_xf_terminal`)."""

    def __init__(self, stream: Any):
        self._xf_terminal = stream

    def write(self, s: str) -> int:
        logp = _log.get()
        if logp is None:
            return self._xf_terminal.write(s)
        with open(logp, "a") as f:
            return f.write(s)

    def writelines(self, lines: Iterable[str]) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        if _log.get() is None:
            self._xf_terminal.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._xf_terminal, name)


_output_lock = threading.Lock()


def route_output() -> None:
    """Make what Python code prints inside a job go to the job's log (wraps `sys.stdout` and
    `sys.stderr`, unless they already are)."""
    with _output_lock:
        for name in ("stdout", "stderr"):
            stream = getattr(sys, name)
            if stream is not None and not isinstance(stream, _JobOutput):
                setattr(sys, name, _JobOutput(stream))


def file_hash(p: Path) -> str:
    """Content hash of a file, cached by (path, size, mtime_ns)."""
    st = p.stat()
    key = (str(p), st.st_size, st.st_mtime_ns)
    if key not in _hashes:
        with open(p, "rb") as f:
            _hashes[key] = hashlib.file_digest(f, "sha256").hexdigest()[:20]
    return _hashes[key]


class Node:
    """One artifact of the build graph, registered by id."""

    def __init__(self, kind: type[Artifact], rule: Any, point: Point, ctx: Ctx, run: Callable):
        self.kind, self.rule, self.point, self.run = kind, rule, point, run
        self.reads, self.globs, self.paths, self.deps = ctx.reads, ctx.globs, ctx.paths, ctx.deps
        self.id = H(rule.name, kind._xf_kind, rule.version, self.reads, self.globs,
                    sorted(d.id for d in self.deps))
        self.fp: str | None = None
        self.chosen_fp: str | None = None
        self.file_hashes: dict[str, str] = {}
        # the chosen entry was built while these files changed; dependents then see `key`, unique
        # to that build, rather than its fp
        self.inputs_changed: list[str] = []
        self.changed_key: str | None = None
        self.status: str | None = None   # fresh | outdated | stale | missing (decided before building)
        self.action: str | None = None   # use | reuse | build | skip (not up to date, but not needed)
        self.renews = False   # --rebuild asked for this node, or for one below it
        self.asked = self.fetched = False   # the engine's source was asked for it, and had it
        self.result: Artifact | Outcome | None = None   # None while undecided, unbuilt or skipped
        self.decided = False
        self.fut: Future | None = None   # set once something needs the node

    @property
    def key(self) -> str | None:
        """What dependents' fps use: the chosen entry's fp, or its `changed_key`."""
        return self.changed_key or self.chosen_fp

    @property
    def name(self) -> str:
        """`kind id12` for messages."""
        return f"{self.kind._xf_kind} {self.id[:12]}"

    def final(self) -> str:
        """Status after execution: fresh, built, reused (stale), outdated (reused), skipped (not
        up to date, but nothing needed it), or the outcome's."""
        if isinstance(self.result, Outcome):
            return self.result.status
        if self.action == "reuse" and self.status == "outdated":
            return "outdated"
        return {"use": "fresh", "reuse": "reused", "build": "built", "skip": "skipped"}.get(self.action or "", "?")


class LocalExecutor:
    """Thread executor that starts a job only when its resource demands fit the capacities."""

    def __init__(self, caps: dict[str, int]):
        self.caps, self.used = caps, dict.fromkeys(caps, 0)
        self.queue: list[tuple[Callable, dict[str, int], Future]] = []
        self.lock = threading.Lock()
        self.warned: set[tuple[str, int]] = set()

    def submit(self, fn: Callable[[], Any], demand: dict[str, int]) -> Future:
        """Queue `fn` with resource `demand`; demands above capacity are clamped (job runs alone)."""
        d = {}
        for k, v in demand.items():
            if v > self.caps[k] and (k, v) not in self.warned:
                self.warned.add((k, v))
                warn(f"demand {k}={v} exceeds capacity {self.caps[k]}; clamped, the job runs alone")
            d[k] = min(v, self.caps[k])
        fut: Future = Future()
        with self.lock:
            self.queue.append((fn, d, fut))
        self._dispatch()
        return fut

    def _dispatch(self) -> None:
        with self.lock:
            for job in list(self.queue):
                if all(self.used[k] + v <= self.caps[k] for k, v in job[1].items()):
                    self.queue.remove(job)
                    for k, v in job[1].items():
                        self.used[k] += v
                    threading.Thread(target=self._run, args=job, daemon=True).start()

    def _run(self, fn: Callable, demand: dict[str, int], fut: Future) -> None:
        try:
            res, err = fn(), None
        except BaseException as e:  # pragma: no cover - jobs return outcomes
            res, err = None, e
        with self.lock:
            for k, v in demand.items():
                self.used[k] -= v
        self._dispatch()
        fut.set_exception(err) if err else fut.set_result(res)


class _Entry:
    def __init__(self, owner: int):
        self.owner, self.done = owner, threading.Event()
        self.value: Node | None = None
        self.error: BaseException | None = None


class Engine:
    """One invocation: plans requests, decides freshness bottom-up without building, then builds
    top-down what the requests need."""

    def __init__(self, flow: Any, *, stale: str = "auto", force: Iterable[Any] = (), renew: bool = False,
                 jobs: int | None = None, dry: bool = False, source: Any = None,
                 pins: dict[str, str] | None = None):
        if stale not in ("auto", "reuse", "rebuild"):
            raise FlowError(f"stale policy must be auto, reuse or rebuild, got {stale!r}")
        self.flow, self.schema, self.root = flow, flow.schema(), Path(flow.root).resolve()
        self.stale, self.dry = stale, dry
        self.renew = renew   # rebuild whatever isn't fresh: stale (sticky too) and outdated
        self.source = source   # other machines, asked before building (share/)
        self.pins = pins   # id -> fp of the older builds to reuse, instead of deciding that here
        self.told: set[str] = set()   # reuses (stale, outdated) already warned about
        self.force = {flow.kind(k)._xf_kind for k in force}
        self.store = Store(self.root)
        self.entry_path = re.compile(re.escape(repr(str(self.store.dir))[1:-1]) + r"/([0-9a-f]{20})/([0-9a-f]{20})")
        self.executor = LocalExecutor({**flow.resources, **({"cpu": jobs} if jobs else {})})
        self.memo: dict[tuple[type, Point], _Entry] = {}
        self.nodes: dict[str, Node] = {}
        self.waiting: dict[int, _Entry] = {}
        # Rules of a sweep glob and hash the same source trees: an invocation reads each glob,
        # and each distinct file set's hashes and canonical JSON, once (SPEC 5.2 allows this).
        self.globs: dict[tuple[str, ...], tuple[Path, ...]] = {}
        self.filesets: dict[tuple[str, ...], tuple[dict[str, str], str]] = {}
        self.glob_lock = threading.RLock()
        self.lock = threading.RLock()
        self.deciding = threading.RLock()   # held to decide a node; taken before `lock`, never after
        self.local = threading.local()

    # ---- planning ------------------------------------------------------------------

    def plan(self, kind: Any, point: Point) -> Node:
        """Plan (kind, point), memoized; concurrent requests wait, cycles raise."""
        kind = self.flow.kind(kind)
        me, key = threading.get_ident(), (kind, point)
        stack = self.local.__dict__.setdefault("stack", [])
        with self.lock:
            e = self.memo.get(key)
            mine = e is None
            if e is None:
                e = self.memo[key] = _Entry(me)
            elif not e.done.is_set():
                t: int | None = e.owner
                while t is not None:
                    if t == me:
                        raise FlowError("dependency cycle: " + " -> ".join([*stack, kind._xf_kind]))
                    w = self.waiting.get(t)
                    t = w.owner if w and not w.done.is_set() else None
                self.waiting[me] = e
        if mine:
            stack.append(kind._xf_kind)
            try:
                e.value = self._plan(kind, point)
            except BaseException as x:
                if not isinstance(x, (FlowError, NotApplicable, Infeasible)) and \
                        not getattr(x, "_xf_shown", False):
                    say(f"error while planning {kind._xf_kind} at {point}:\n{traceback.format_exc()}")
                    x._xf_shown = True  # type: ignore[attr-defined]
                e.error = x
            finally:
                stack.pop()
                e.done.set()
        else:
            e.done.wait()
            with self.lock:
                self.waiting.pop(me, None)
        if e.error is not None:
            raise e.error
        return e.value  # type: ignore[return-value]

    def _plan(self, kind: type[Artifact], point: Point) -> Node:
        cfg = self.schema.flatten(point)
        rules = self.flow.rules_for(kind)
        ok = [r for r in rules if r.applies(cfg)]
        if not ok:
            raise NotApplicable(f"no rule for {kind._xf_kind} applies at {point}; candidates: "
                                + ", ".join(r.describe() for r in rules))
        if len(ok) > 1:
            raise FlowError(f"rules {', '.join(r.name for r in ok)} all produce {kind._xf_kind} at "
                            f"{point}; make their `when` conditions disjoint")
        ctx = Ctx(self, point, cfg)
        node = Node(kind, ok[0], point, ctx, self._call_plan(ok[0], ctx))
        with self.lock:
            return self.nodes.setdefault(node.id, node)

    @staticmethod
    def _call_plan(rule: Any, ctx: Ctx) -> Callable:
        try:
            run = rule.fn(ctx)
        finally:
            ctx._sealed = True
        if not callable(run):
            raise FlowError(f"{rule.name}: plan must return the run callable, got {run!r}")
        return run

    def action(self, action: Any, point: Point) -> Callable:
        """Plan `action` at `point` and build its deps; return its run callable."""
        cfg = self.schema.flatten(point)
        if not action.applies(cfg):
            raise NotApplicable(f"action {action.describe()} does not apply at {point}")
        ctx = Ctx(self, point, cfg)
        with self._using():
            run = self._call_plan(action, ctx)
            self.action_deps = ctx.deps
            self._get(ctx.deps)
        for d in ctx.deps:
            r = d.result
            if isinstance(r, Outcome) and r.status != "pending":
                raise (Infeasible if r.status == "infeasible" else Blocked)(
                    f"{d.name} {r.status}: {r.reason}")

        def held(work: Path) -> Any:
            with self._using(), self._hold(action.resources, f"{action.name} {point}"), self._in(work):
                return run(work)
        return held

    def _using(self) -> contextlib.AbstractContextManager[Any]:
        """Keeps gc out of the store; nothing for a dry run, which writes nothing."""
        return contextlib.nullcontext() if self.dry else self.store.in_use()

    def _hold(self, demand: dict[str, int], label: str) -> contextlib.AbstractContextManager[Any]:
        """The flow's `hold` for a run's declared demand; nothing without one or for no demand."""
        hold = self.flow.hold
        return hold(dict(demand), label) if hold and demand else contextlib.nullcontext()

    @contextlib.contextmanager
    def _in(self, out: Path) -> Iterator[None]:
        """While a run writes to `out`: what `rel()` and `sh()` go by."""
        token = _where.set(_Where(Path(out), self.root, self.store.dir))
        try:
            yield
        finally:
            _where.reset(token)

    def _get(self, nodes: list[Node]) -> None:
        """Have the results of what was requested, or an outcome for each."""
        if self.source:
            self.source.prepare(self, nodes)
        for f in [self.ensure(n) for n in nodes]:
            f.result()
        if self.source:
            self.source.finish()

    def wait(self, node: Node) -> Artifact:
        """Block until `node` is built (for `c.value()`); raise if it produced no artifact."""
        r = self.ensure(node).result()
        if isinstance(r, Artifact):
            return r
        if r.status == "infeasible":
            raise Infeasible(f"{node.kind._xf_kind} infeasible: {r.reason}")
        if r.status == "pending":
            raise Pending(f"needs {node.name} built first (dynamic dependency)", node)
        raise Blocked(f"{node.name} {r.status}: {r.reason}")

    # ---- deciding and building -----------------------------------------------------

    def glob(self, *patterns: str) -> tuple[Path, ...]:
        """The files (not directories) matching any of some absolute globs, sorted as paths sort;
        read once per invocation (planning threads wait for the first rather than glob too).
        Nothing in the store matches: outputs are never sources (`build/` isn't hidden, so
        `**` would otherwise reach into it)."""
        store = os.path.join(str(self.store.base), "")
        with self.glob_lock:
            if patterns not in self.globs:
                hits = {Path(os.path.normpath(p)) for g in patterns for p in glob.glob(g, recursive=True)
                        if os.path.isfile(p) and not os.path.abspath(p).startswith(store)} \
                    if len(patterns) == 1 else {p for g in patterns for p in self.glob(g)}
                self.globs[patterns] = tuple(sorted(hits, key=path_order))
            return self.globs[patterns]

    def ensure(self, node: Node) -> Future:
        """Future of `node`'s result, for whoever needs it: a request, a build that reads it, or
        `c.value()`. What is up to date is there at once; anything else is built, its deps first."""
        self.decide(node)
        with self.lock:
            if node.fut is not None:
                return node.fut
            node.fut = Future()
            if node.action == "skip":
                node.action = "build"
        self._advance(node)
        return node.fut

    def decide(self, node: Node, again: bool = False) -> None:
        """Settle `node`'s fp, status and action, its deps' first, without building anything: a dep
        that isn't up to date counts as built from what is there now, so its fp is known. Done
        once per node, and `again` when deps it waited for are done."""
        with self.deciding:
            if node.decided and not again:
                return
            for d in node.deps:
                self.decide(d)
            try:
                node.result = self._decide(node)
            except Exception as e:
                node.result = Outcome("failed", f"{type(e).__name__}: {e}")
            node.renews = any(d.renews for d in node.deps) or node.result is None and (
                node.kind._xf_kind in self.force or self.renew and node.status != "missing")
            node.decided = True

    def _advance(self, node: Node, waited: frozenset[str] = frozenset()) -> None:
        """Take `node`, which something needs, further: wait for what it needs in turn (`waited`:
        what it has waited for already), then build it unless its result is there, or elsewhere."""
        if self.source and node.result is None and not node.asked:
            node.asked = True

            def told(f: Future) -> None:
                if isinstance(f.result(), Outcome):
                    return self._finish(node, f.result())
                node.fetched = f.result()
                if node.fetched:
                    self.decide(node, again=True)
                self._advance(node, waited)
            return self.executor.submit(lambda: self.source.find(self, node), {}).add_done_callback(told)
        try:
            needs = [d for d in self._needs(node) if d.id not in waited]
        except Exception as e:
            return self._finish(node, Outcome("failed", f"{type(e).__name__}: {e}"))
        if needs:
            left = [len(needs)]

            def dep_done(_: Any) -> None:
                with self.lock:
                    left[0] -= 1
                    if left[0]:
                        return
                if not self.dry:   # they may have come out differently: infeasible, or with changed inputs
                    self.decide(node, again=True)
                node.result = self._blocked_by(needs) or node.result
                self._advance(node, waited | {d.id for d in needs})
            for f in [self.ensure(d) for d in needs]:
                f.add_done_callback(dep_done)
        elif node.result is not None:
            self._finish(node, node.result)
        elif self.dry:
            self._finish(node, Outcome("pending", "would be built"))
        else:
            self.executor.submit(lambda: self._build(node), node.rule.resources).add_done_callback(
                lambda f: self._finish(node, f.result() if f.exception() is None else
                                       Outcome("failed", f"{type(f.exception()).__name__}: {f.exception()}")))

    def _finish(self, node: Node, res: Artifact | Outcome) -> None:
        node.result = res
        node.fut.set_result(res)  # type: ignore[union-attr]

    def _needs(self, node: Node) -> list[Node]:
        """The deps to have before `node` is done. To build it: all of its own. If its result is
        there: those --rebuild asked for, and those whose missing entries the artifact points into
        (a `Path` passed on from a dep, or a path within a string)."""
        if node.result is None:
            return node.deps
        needs = {d.id: d for d in node.deps if d.renews}
        if isinstance(node.result, Artifact):
            refs = set(self.entry_path.findall(repr(fields(node.result)))) - {(node.id, node.chosen_fp)}
            needs |= {d.id: d for d in (self._below(node) if refs else [])
                      if (d.id, d.fp) in refs and d.fp not in self.store.complete(d.id)}
        return list(needs.values())

    @staticmethod
    def _below(node: Node) -> list[Node]:
        """`node`'s deps, all the way down, each once."""
        found, todo = {}, list(node.deps)
        while todo:
            n = todo.pop()
            if n.id not in found:
                found[n.id] = n
                todo += n.deps
        return list(found.values())

    @staticmethod
    def _blocked_by(deps: list[Node]) -> Outcome | None:
        """What `deps` without an artifact make of a node that needs them: blocked or infeasible."""
        bad = [d for d in deps if isinstance(d.result, Outcome) and d.result.status != "pending"]
        for d in sorted(bad, key=lambda d: d.result.status == "infeasible"):  # type: ignore[union-attr]
            r: Outcome = d.result  # type: ignore[assignment]
            if r.status == "infeasible":
                return Outcome("infeasible", f"{d.kind._xf_kind} infeasible: {r.reason}")
            return Outcome("blocked", f"{d.name} {r.status}: {r.reason}")
        return None

    def _decide(self, node: Node) -> Artifact | Outcome | None:
        """`node`'s stored result if it can be used, or an outcome; None if it isn't up to date."""
        node.inputs_changed, node.changed_key = [], None
        # An infeasible dep settles it, and one without a key can't be judged. One whose build failed
        # doesn't matter here: it blocks what needs it (_advance), not what is there already.
        bad = self._blocked_by([d for d in node.deps if d.key is None or
                                isinstance(d.result, Outcome) and d.result.status == "infeasible"])
        if bad:
            return bad
        key = tuple(node.globs)   # a node's files are its globs' (cached) matches
        if key not in self.filesets:
            # relative to the project, but for what an absolute glob finds elsewhere (a PDK): the way
            # there from the project differs between machines, its path needn't
            fixed = {p for g in node.globs if os.path.isabs(g) for p in self.glob(str(Path(g)))
                     if not p.is_relative_to(self.root)}
            hashes = {str(p) if p in fixed else os.path.relpath(p, self.root): file_hash(p) for p in node.paths}
            self.filesets[key] = (hashes, canon(hashes))
        node.file_hashes, files = self.filesets[key]
        deps = {d.id: d.key for d in node.deps}
        # = H(node.id, node.rule.code, node.file_hashes, deps), with the file set's JSON reused
        node.fp = hashlib.sha256(f"[{canon(node.id)},{canon(node.rule.code)},{files},{canon(deps)}]"
                                 .encode()).hexdigest()[:20]
        done = self.store.complete(node.id)   # those built while their inputs changed are never fresh
        node.status = "fresh" if node.fp in done and node.fp not in self.store.changed(node.id) else \
            self._why_not_fresh(node) if done else "missing"
        forced = node.kind._xf_kind in self.force and not node.fetched
        if self.pins and node.id in self.pins:   # what to build from was decided elsewhere
            node.action, node.chosen_fp = "reuse", self.pins[node.id]
            r = self.store.load(node.kind, node.id, node.chosen_fp)
            return r if r or self.dry else Outcome("failed", f"the build {node.chosen_fp} to reuse isn't here")
        if node.status == "fresh" and not forced:
            r = self.store.load(node.kind, node.id, node.fp)
            if r is not None:
                node.action, node.chosen_fp = "use", node.fp
                if not self.dry:
                    with contextlib.suppress(OSError):   # a store that can only be read
                        self.store.use(node.id, node.fp)
                return r
            node.status = "missing"  # stored result no longer matches its kind
        # outdated (only the rule's code changed): reused, with a warning at the end of the run;
        # stale (its inputs changed): rebuilt, unless sticky or --stale=reuse
        if not forced and not self.renew and self.pins is None and (
                node.status == "outdated" or node.status == "stale" and (
                self.stale == "reuse" or self.stale == "auto" and node.rule.sticky)):
            if self.source and not node.fetched and self.source.find(self, node, reuse=True) is True:
                node.fetched = True   # the exact result, from elsewhere
                return self._decide(node)
            fp = self.store.latest(node.id)
            r = self.store.load(node.kind, node.id, fp) if fp else None
            if r is not None:
                m = self.store.meta(node.id, fp) or {}
                node.inputs_changed, node.changed_key = m.get("inputs_changed", []), m.get("changed_key")
                if node.status == "stale" and node.id not in self.told:
                    self.told.add(node.id)
                    why = ", built while its inputs changed" if node.changed_key else ""
                    warn(f"reusing stale {node.name}{' (sticky' + why + ')' if node.rule.sticky else ''}; "
                         f"rebuild with --rebuild {node.kind._xf_kind} (or --rebuild for everything)")
                node.action, node.chosen_fp = "reuse", fp
                return r
        node.action, node.chosen_fp = "build" if node.fut else "skip", node.fp   # built once needed
        return None

    def _rebuild_hint(self, node: Node) -> str:
        """For a run that read a field an input's build lacks: every such input to rebuild, and
        the command that renews all that's outdated."""
        lacking = [d for d in node.deps if isinstance(d.result, Artifact) and missing_fields(d.result)]
        cmd = lambda n: f"xflow get {n.kind._xf_kind} {assignments(n.point.recipe())}".rstrip()
        return ("\n  inputs built by older code, lacking fields "
                + ", ".join(f"{d.kind._xf_kind}.{f}" for d in lacking for f in missing_fields(d.result)) + ":"
                + "".join(f"\n    {cmd(d)} --rebuild {d.kind._xf_kind}" for d in lacking)
                + f"\n  or renew everything outdated:\n    {cmd(node)} --rebuild") if lacking else ""

    def _changed_inputs(self, node: Node) -> list[str]:
        """Files whose contents differ from those `node`'s fp was computed from: its declared
        files and its deps', all the way down, since its fp covers theirs and a dep's artifact
        may point at them (a file list read by the tool)."""
        # nodes with the same globs share one set of hashes
        filesets = {id(n.file_hashes): n.file_hashes for n in [node, *self._below(node)]}
        changed = set()
        for hashes in filesets.values():
            for rel, h in hashes.items():
                if rel not in changed:
                    try:
                        if file_hash(Path(os.path.normpath(self.root / rel))) == h:
                            continue
                    except OSError:
                        pass
                    changed.add(rel)
        return sorted(changed)

    def _why_not_fresh(self, node: Node) -> str:
        """"outdated" if the latest build differs only in the rule's code (its files and deps are
        the same), else "stale": its inputs changed (or changed while it was built)."""
        latest = self.store.latest(node.id)
        m = self.store.meta(node.id, latest) if latest else None
        if m and not m.get("changed_key") and m.get("code") != node.rule.code and m.get("files") == node.file_hashes \
                and {d["id"]: d.get("key", d["fp"]) for d in m.get("deps", [])} == {d.id: d.key for d in node.deps}:
            return "outdated"
        return "stale"

    def _build(self, node: Node) -> Artifact | Outcome:
        try:
            with self.store.lock(node.id), contextlib.ExitStack() as held:
                if node.kind._xf_kind not in self.force and \
                        node.fp in self.store.complete(node.id) - self.store.changed(node.id):
                    r = self.store.load(node.kind, node.id, node.fp)  # built by another process
                    if r is not None:
                        node.action = "use"
                        return r
                try:   # the flow's hold (§7): may wait for resources other processes share
                    held.enter_context(self._hold(node.rule.resources, f"{node.name} {node.point}"))
                except Exception as e:
                    say(f"FAILED {node.name}: hold raised {type(e).__name__}: {e}")
                    return Outcome("failed", f"hold raised {type(e).__name__}: {e}")
                out = self.store.prepare(node.id, node.fp)  # type: ignore[arg-type]
                say(f"build {node.name} {node.point}")
                (out / "crossflow.log").touch()
                route_output()
                t0, token = time.time(), _log.set(out / "crossflow.log")
                try:
                    with self._in(out):
                        result: Artifact | Outcome = node.run(out)
                    if not isinstance(result, node.kind):
                        raise FlowError(f"rule {node.rule.name} returned {result!r}, expected a "
                                        f"{node.kind.__name__}")
                    result.out = out
                except Infeasible as e:
                    result = Outcome("infeasible", e.reason)
                except BaseException as e:  # sys.exit() in a rule fails it like any error
                    with open(out / "crossflow.log", "a") as f:
                        f.write(traceback.format_exc())
                    tail = (out / "crossflow.log").read_text(errors="replace").splitlines()[-20:]
                    dest = self.store.fail(node, out)
                    hint = self._rebuild_hint(node) if isinstance(e, MissingField) else ""
                    msg = str(e).split(" Rebuild it: ")[0] if hint else str(e)   # the hint lists them all
                    say(f"FAILED {node.name}: {msg}{hint}\n  (see {dest})" + "".join(f"\n  | {t}" for t in tail))
                    return Outcome("failed", f"{type(e).__name__}: {msg}{hint} (see {dest})")
                finally:
                    _log.reset(token)
                changed = self._changed_inputs(node)
                if changed:   # the tool may have read either contents: kept in place, never fresh
                    node.inputs_changed, node.changed_key = changed, H(node.fp, changed, time.time_ns())
                    warn(f"{node.name}: {', '.join(changed[:3])}{', …' if len(changed) > 3 else ''} "
                         "changed while it was built, so it may be of either version; it is kept as "
                         "stale: rebuilt next time, or reused with a warning if its rule is sticky")
                self.store.commit(node, out, result, t0)
                return result
        except Exception as e:
            return Outcome("failed", f"{type(e).__name__}: {e}")

    # ---- requests --------------------------------------------------------------------

    def run(self, kind: Any, points: list[Point]) -> list[tuple[Point, Node | None, Any]]:
        """Plan all points (in a thread pool), then build; one (point, node, result) per point."""
        kind = self.flow.kind(kind)

        def request(p: Point) -> Node | Outcome:
            try:
                return self.plan(kind, p)
            except NotApplicable as e:
                return Outcome("n/a", e.reason)
            except Infeasible as e:
                return Outcome("infeasible", e.reason)
            except (Pending, Blocked) as e:
                return Outcome("pending" if isinstance(e, Pending) else "blocked", str(e))
            except Exception as e:
                return Outcome("failed", f"{type(e).__name__}: {e}")
        with self._using():
            with ThreadPoolExecutor(max_workers=max(1, min(32, len(points)))) as pool:
                planned = list(pool.map(request, points))
            self._get([n for n in planned if isinstance(n, Node)])
        self._tell_outdated()
        return [(p, n, n.result) if isinstance(n, Node) else (p, None, n)
                for p, n in zip(points, planned)]

    def _tell_outdated(self) -> None:
        """One warning for the outdated builds this invocation reused (and hadn't mentioned)."""
        new = [n for n in list(self.nodes.values()) if n.final() == "outdated" and n.id not in self.told]
        if new and not self.dry:
            self.told |= {n.id for n in new}
            names = ", ".join(n.name for n in new[:3]) + (", …" if len(new) > 3 else "")
            warn(f"reused {len(new)} outdated build{'s' if len(new) > 1 else ''} ({names}): their rule's code "
                 "changed since, so they may differ from what it makes now. --rebuild renews them "
                 "(or bump the rule's version= when its results change)")

    def graph(self) -> list[Node]:
        """All planned nodes, dependencies first."""
        seen: set[str] = set()
        out: list[Node] = []

        def visit(n: Node) -> None:
            if n.id not in seen:
                seen.add(n.id)
                for d in n.deps:
                    visit(d)
                out.append(n)
        for n in list(self.nodes.values()):
            visit(n)
        return out
