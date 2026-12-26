"""What an engine asks before it builds: has another machine got the result, or shall one build it?"""
from __future__ import annotations

import contextlib
import getpass
import json
import os
import signal
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..config import VERSION, FlowError, H, canon, say
from ..engine import Engine, Node
from ..rules import Artifact, Outcome
from .check import look, named
from .hub import Hub
from .place import ASK, LOST, REPLY, USE, Entry, Lost, Place
from .queue import used


class Source:
    """The machines a command names: `workers`, asked for heavy results before those are built; `on`,
    one of which builds whatever is missing; and `hub`, asked first, and given the heavy results that
    the command used. An engine calls `prepare` with what was requested, then `find` for each
    artifact that it needs and hasn't got, and `finish` in the end."""

    poll = 5.0         # seconds between two looks at a build that goes on elsewhere
    patience = 600.0   # seconds to try to get a lost connection back
    away = 86400.0     # seconds that others leave a detached run to whoever started it

    def __init__(self, root: Path, workers: str | None, on: str | None = None, hub: str | None = None, *,
                 detach: bool = False, jobs: int | None = None, file: str | None = None):
        self.root = Path(root).resolve()
        once = {(p.name, p.path): p for p in places(self.root, on) + places(self.root, workers)}
        self.by = me()
        self.hub = Hub(hub, self.root, self.by) if hub else None
        self.places = [*([self.hub] if self.hub else []), *once.values()]
        self.builders = [once[p.name, p.path] for p in places(self.root, on)]
        self.on = self.builders[0] if len(self.builders) == 1 else None   # the one that builds, once it is chosen
        self.detach, self.jobs, self.file = detach, jobs, file and os.path.relpath(file, self.root)
        self.tell: Callable[[str], None] = say   # where messages go
        self.lock = threading.Lock()
        self.there: dict[str, list[str]] = {}   # id -> its outcome, if any, of what `on` was asked for
        self.looked: set[str] = set()   # ids that the machines were asked for
        self.batch: tuple[list[Node], Future] | None = None
        self.choosing = threading.Lock()
        self.active: dict[str, Place] = {}   # the runs to stop on Ctrl+C
        self.stopped = threading.Event()   # by Ctrl+C
        self.claimed: set[Entry] = set()   # on the hub, for what this command builds
        self.renewing = False
        self.shared: set[Entry] = set()       # what the hub has
        self.copier = ThreadPoolExecutor(1)   # copies to the hub, one after another, while the builds go on
        self.sharing: list[Future] = []       # what is to be copied there, now or once it is built
        if (self.builders or self.hub) and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, self._interrupted)

    # ---- called by the engine --------------------------------------------------------

    def prepare(self, eng: Engine, nodes: list[Node]) -> None:
        """Before the requested `nodes` are built: have `on` build them. Dry: tell what would happen."""
        for n in nodes:
            eng.decide(n)
        if self.hub and not eng.dry and self.hub.reach():   # what is here already
            self._share(eng, [n for n in eng.graph() if n.status == "fresh" and n.result is not None], [])
        need = [n for n in nodes if n.renews or n.result is None]
        if eng.dry:
            self._preview(eng, need)
        elif self.builders and need:
            self._build(eng, need)

    def find(self, eng: Engine, node: Node, reuse: bool = False) -> bool | Outcome:
        """Get `node`'s result from another machine; False if it is to be built here. `reuse`: there
        is an older one here that will do, so don't wait for a build that goes on elsewhere."""
        if eng.dry:
            return False
        try:
            if reuse or not self.builders:
                got = self._look(eng, node, wait=not reuse, claim=not reuse)
                if self.hub and node.rule.heavy and not got and not reuse:   # built here
                    done: Future = Future()
                    self.sharing.append(done)
                    assert node.fut
                    node.fut.add_done_callback(lambda _: self._share(eng, [node], [node], done=done))
                return got
            if node.id not in self.there:   # a result that a plan reads
                self._together(eng, node)
            if node.fetched:
                return True
            assert self.on
            if self._fetch(eng, node, self.on):
                return True
            if self.detach:
                return Outcome("pending", f"being built on {self.on.name}")
            status, reason = self.there[node.id]
            return Outcome(status, reason if status == "infeasible" else f"on {self.on.name}: {reason}")
        except Exception as e:
            return Outcome("failed", str(e) if isinstance(e, FlowError) else f"{type(e).__name__}: {e}")

    def finish(self) -> None:
        """Once everything is built: wait until the hub has it."""
        while self.sharing:
            self.sharing.pop().result()
        self._release(self.claimed)

    # ---- results that are there --------------------------------------------------------

    def _look(self, eng: Engine, node: Node, wait: bool = True, claim: bool = False) -> bool:
        """Fetch `node`, if it is heavy, from the first machine that has it, waiting for one that is
        building it (not for those that may build: the one that does joins in). `claim`: if none has
        it, this one builds it, so tell the hub."""
        if not node.rule.heavy or node.kind._xf_kind in eng.force:
            return False
        assert node.fp
        waits: dict[Place, float] = {}   # since when a machine that was building it can't be reached
        whose = ""
        while True:
            if self.stopped.is_set():
                raise FlowError("stopped")
            if waits and node.fp in eng.store.complete(node.id) - eng.store.changed(node.id):
                return True   # another command has built it here
            busy, states = [], self._ask(node, claim)
            if claim and (self.hub, "") in states:
                self._hold({(node.id, node.fp)})
            for w, state in states:
                if state == "here" and self._fetch(eng, node, w):
                    if w is not self.hub:
                        self._share(eng, [*eng._below(node), node], [node], w)
                    return True
                if state and state != "here" and w not in self.builders:
                    busy.append(w)
                    if self._drop_abandoned(node, w, state):
                        break
                    if w not in waits:
                        whose = whose_build(w, state)
                        self.tell(f"{node.name}: being built {whose}; waiting for it (--rebuild {node.kind._xf_kind} doesn't)")
                    waits[w] = 0.0
                elif state is None and w in waits:
                    waits[w] = waits[w] or time.time()
                    if time.time() - waits[w] < self.patience:
                        busy.append(w)
            if not busy or not wait:
                if waits:
                    self.tell(f"{node.name}: not finished {whose}")
                return False
            self.stopped.wait(self.poll)

    def _drop_abandoned(self, node: Node, place: Place, state: str) -> bool:
        """Release the claim of a command in this checkout that was killed."""
        if place is not self.hub or not self.hub.abandoned(key := state.split(" ")[1]):
            return False
        with contextlib.suppress(FlowError):
            self.hub.release([(node.id, node.fp or "")], key)
        return True

    def _ask(self, node: Node, claim: bool = False) -> list[tuple[Place, str | None]]:
        """What each machine says about `node`, asked at the same time."""
        assert node.fp
        fp = node.fp
        with ThreadPoolExecutor(max(1, len(self.places))) as pool:
            return list(zip(self.places, pool.map(lambda w: w.ask(node.id, fp, claim) if w.reach() else None, self.places)))

    def _fetch(self, eng: Engine, node: Node, place: Place) -> bool:
        """Copy `node`'s result from `place`, and the entries that its fields and files name; False
        if it can't."""
        assert node.fp
        if not place.reach():
            return False
        if place.base == str(eng.store.base) and not place.host:   # `--on .`
            return node.fp in eng.store.complete(node.id)
        if not self._copy(eng, place, node.id, node.fp):
            return False
        self.tell(f"fetched {node.name} from {place.name}")
        found, names = look(eng.flow, eng.store, node.id, node.fp)
        if found:
            self.tell(f"warning: {node.name} holds paths of the machine that built it, such as {found[0].path} in "
                      f"{found[0].where}; if something fails over them, see `xflow check`")
        todo = names
        while todo:
            i, fp = todo.pop()
            if fp not in eng.store.complete(i):
                if self._copy(eng, place, i, fp):
                    todo |= look(eng.flow, eng.store, i, fp)[1]
                elif i in eng.nodes:   # else it may only look like one
                    self.tell(f"warning: {node.name} names {eng.nodes[i].name}, which {place.name} hasn't got")
        return eng.store.load(node.kind, node.id, node.fp) is not None

    def _copy(self, eng: Engine, place: Place, id: str, fp: str) -> bool:
        """Copy an entry from `place`, also if the connection breaks meanwhile."""
        end = 0.0
        while True:
            try:
                return place.fetch(eng.store, id, fp)
            except Lost as e:
                if not end:
                    self.tell(f"warning: {e}; trying again for {self.patience / 60:.0f} minutes")
                    end = time.time() + self.patience
                if time.time() > end or self.stopped.wait(self.poll):
                    return False

    # ---- the hub -----------------------------------------------------------------------

    def _share(self, eng: Engine, nodes: list[Node], built: list[Node], source: Place | None = None,
               done: Future | None = None) -> None:
        """Put the heavy ones of `nodes` that are up to date here (or at `source`) on the hub, in the
        background, unless it has them. After that, others may build those of `built` that it still
        hasn't got."""
        hub, done = self.hub, done or Future()
        if not hub:
            return
        self.sharing.append(done)
        ours = {(n.id, n.fp): n for n in nodes if n.rule.heavy and n.fp}

        def copy() -> None:
            try:
                asked = {e: USE for e in ours if e not in self.shared}
                if not asked or self.stopped.is_set() or not hub.reach():
                    return
                states = hub.states(asked)
                if states is None:
                    raise FlowError(f"{hub.name} can't be reached")
                here = {e for e, state in states.items() if state == "here"}
                lacks = [e for e in asked if e not in here]
                if source:
                    reply = source.agent("names", {"file": self.file, "entries": lacks}) if lacks else []
                    found = {(i, fp): {(x, y) for x, y in names} for i, fp, names in reply}
                else:
                    found = named(eng.flow, eng.store, lacks, pure=True)
                here |= {e for e, state in (hub.states({e: ASK for e in found if e not in asked}) or {}).items() if state == "here"}
                for e, names in found.items():
                    if e not in here and not self.stopped.is_set():
                        if e in ours:
                            self.tell(f"sending {ours[e].name} to {hub.name}")
                        hub.send(source or self._here(eng), *e, names)
                        here.add(e)
                self.shared |= here
            except Exception as e:
                if not self.stopped.is_set():
                    self.tell(f"warning: {e}; the same command tries to share it again")
            finally:
                try:
                    if not self.stopped.is_set():
                        self._release({(n.id, n.fp or "") for n in built})
                finally:
                    done.set_result(None)
        self.copier.submit(copy)

    def _hold(self, entries: set[Entry]) -> None:
        """Keep claims for as long as this command needs them."""
        def renew() -> None:
            while self.hub and not self.stopped.wait(self.hub.lease / 4):
                with self.lock:
                    self.renewing = bool(self.claimed)
                    if not self.claimed:
                        return
                with contextlib.suppress(FlowError):
                    self.hub.renew(set(self.claimed), self.hub.lease)
        with self.lock:
            self.claimed |= entries
            first, self.renewing = not self.renewing, True
        if first:
            threading.Thread(target=renew, daemon=True).start()

    def _release(self, entries: set[Entry]) -> None:
        """Let others build what this command has claimed and not built."""
        with self.lock:
            entries = entries & self.claimed
            self.claimed -= entries
        if self.hub and entries:
            with contextlib.suppress(FlowError):   # then the claims run out
                self.hub.release(entries)

    # ---- building there ----------------------------------------------------------------

    def _together(self, eng: Engine, node: Node) -> None:
        """Have `on` build `node`, in one run with what other plans ask for at about the same time."""
        with self.lock:
            first = self.batch is None
            if self.batch is None:
                self.batch = [], Future()
            nodes, done = self.batch
            nodes.append(node)
        if first:
            time.sleep(0.3)
            with self.lock:
                self.batch = None
            try:
                self._build(eng, nodes)
                done.set_result(None)
            except BaseException as e:
                done.set_exception(e)
        done.result()

    def _build(self, eng: Engine, nodes: list[Node]) -> None:
        """Have those of `nodes` that no machine has built on one, once it is certain that it would
        build the same as this one, and that nobody else is at it."""
        seen: set[str] = set()      # what others were building, or had built
        useless: set[str] = set()   # what the hub has, but can't be used
        while True:
            with ThreadPoolExecutor(32) as pool:
                need = [n for n, got in zip(nodes, pool.map(lambda n: self._take(eng, n), nodes)) if not got]
            if not need:
                return
            request = self._request(eng, need)
            with self.choosing:
                on, there = self._choose(eng, need, request)
            build: dict[str, Node] = {}
            send: dict[str, Node] = {}
            for n in need:
                self._sort(eng, n, there, build, send)
            others = self._claim(on, [n for n in build.values() if n.rule.heavy and n.result is None and n.id not in useless
                                      and not (eng.force and n.renews)])
            if not others:
                break
            useless |= {i for i, state in others.items() if state == "here" and i in seen}
            seen |= others.keys()
            self.looked -= others.keys()   # wait for those, and see what is left to build then
        self.there |= dict.fromkeys([*build, *(n.id for n in need)], ["failed", "not built"])
        try:
            for n in send.values():
                self._send(eng, on, n)
            if build:
                self._run(on, request)
        except BaseException:
            self._release({(n.id, n.fp or "") for n in build.values()})
            raise
        if not self.detach:
            self._share(eng, list({m.id: m for n in need for m in [*eng._below(n), n]}.values()), list(build.values()), on)

    def _claim(self, on: Place, nodes: list[Node]) -> dict[str, str]:
        """Tell the hub that `on` builds `nodes`; or, if it has some or others are building them, what it
        says about those (by id)."""
        if not self.hub or not nodes or not self.hub.reach():
            return {}
        self.hub.where = on.name
        entries = {(n.id, n.fp) for n in nodes if n.fp}
        try:
            others = self.hub.claim(entries, self.away if self.detach else self.hub.lease, self.detach)
        except FlowError as e:
            self.tell(f"warning: {e}; going on without it")
            return {}
        if not others and not self.detach:   # else the claims stay when this command ends
            self._hold(entries)
        return {i: state for (i, _), state in others.items()}

    def _choose(self, eng: Engine, need: list[Node], request: dict[str, Any]) -> tuple[Place, dict[str, Any]]:
        """The machine to build on, and what it makes of `need`. Of several, it is the one that
        knows this run already; else the first (as named) that could start at once; else the one with
        the least waiting. One command stays on one machine."""
        able = [self.on] if self.on else self.builders
        with ThreadPoolExecutor(len(able)) as pool:
            able = [w for w, ok in zip(able, pool.map(Place.reach, able)) if ok]
            if len(able) > 1:
                states = dict(zip(able, pool.map(lambda w: attempt(lambda: w.agent("status", {"file": self.file})), able)))
        if not able:
            raise FlowError(f"{' and '.join(w.name for w in self.builders)} can't be reached")
        if len(able) > 1:
            jobs = [n.rule.resources for m in need for n in [m, *eng._below(m)] if n.result is None]
            demand = {k: max(d.get(k, 0) for d in jobs) for k in {k for d in jobs for k in d}}

            def load(w: Place) -> tuple:
                s = states[w]
                if isinstance(s, Exception):
                    return (9,)
                caps, busy, waiting = s["caps"], used(s["builds"]), sum(not b["runs"] for b in s["builds"])
                known = any(r["run"] == request["run"] and r["state"] in ("running", "done") for r in s["runs"])
                fits = all(caps.get(k, 0) >= v for k, v in demand.items())
                free = not waiting and all(caps.get(k, 0) >= busy.get(k, 0) + v for k, v in demand.items())
                return not known, not fits, not free, waiting, max((busy.get(k, 0) / caps[k] for k in caps if caps[k]), default=0)
            able.sort(key=load)
        for w in able:
            try:
                there = self._same_plan(eng, w, need, request)
            except FlowError as e:
                if w is able[-1]:
                    raise
                self.tell(f"warning: {e}")
                continue
            if not self.on and not eng.dry:
                self.on = w
                self.tell(f"building on {w.name}")
            return w, there
        raise AssertionError

    def _take(self, eng: Engine, node: Node) -> bool:
        """Fetch a missing `node` if a machine has it; asks once. Not if something below it is to be rebuilt."""
        if node.id in self.looked or node.renews and eng.force or node.result is not None:
            return node.fetched
        self.looked.add(node.id)
        if self._look(eng, node):
            node.asked = node.fetched = True
            eng.decide(node, again=True)
        return node.fetched

    def _request(self, eng: Engine, need: list[Node]) -> dict[str, Any]:
        """What to ask `on` for. `run` names the run: who asks for the same joins it."""
        pins = {}   # the older builds that this machine reuses
        for n in {m.id: m for n in need for m in [n, *eng._below(n)]}.values():
            if n.action == "reuse":
                if n.changed_key:
                    raise FlowError(f"{n.name} was built while its inputs changed, so another machine can't build on it: "
                                    f"renew it with --rebuild {n.kind._xf_kind}")
                pins[n.id] = n.chosen_fp
        want, force = [[n.kind._xf_kind, n.point.recipe()] for n in need], sorted(eng.force)
        return {"version": VERSION, "file": self.file, "want": want, "pins": pins, "force": force, "jobs": self.jobs,
                "by": self.by, "detach": self.detach, "run": H(want, pins, force, [n.fp for n in need])[:12]}

    def _same_plan(self, eng: Engine, on: Place, need: list[Node], request: dict[str, Any]) -> dict[str, Any]:
        """What `on` makes of `need`: its nodes by id. Raises if it would build something else."""
        sent: set[str] = set()
        while True:
            reply = on.agent("plan", request)
            on.base, lacks = reply["base"], {r["lacks"] for r in reply["rows"] if "lacks" in r}
            for i in lacks if not eng.dry else ():   # results that its plans read
                n = eng.nodes.get(i)
                if n is None or i in sent:
                    raise FlowError(f"{on.name} plans something else: it needs {i[:12]}, which isn't "
                                    + ("there though it was sent" if n else "part of the plan here"))
                self._send(eng, on, n)
                sent.add(i)
            if not lacks or eng.dry:
                break
        for n, row in zip(need, reply["rows"]):
            why = row.get("error") or "id" in row and difference(n, row["id"], reply)
            if why:
                raise FlowError(f"{on.name} would build something else: {why}\n"
                                "  Bring its checkout up to date with this one, or build without --on.")
        return reply["nodes"]

    def _sort(self, eng: Engine, node: Node, there: dict[str, Any], build: dict[str, Node], send: dict[str, Node]) -> None:
        """Find out what `on` has to `build` for `node`, and what to `send` it instead: what is heavy and
        is here or on another machine, and what is reused though it isn't up to date."""
        if node.id in build or node.id in send or there[node.id]["fresh"] and not node.renews:
            return
        if (self._take(eng, node) or isinstance(node.result, Artifact)) and (node.rule.heavy or node.action == "reuse"):
            send[node.id] = node
            return
        build[node.id] = node
        for d in node.deps:
            self._sort(eng, d, there, build, send)

    def _send(self, eng: Engine, on: Place, node: Node) -> None:
        """Copy `node`'s result, if it has one, to `on`, and the entries that its fields and files name."""
        found = named(eng.flow, eng.store, [(node.id, node.chosen_fp or "")])
        if found:
            self.tell(f"sending {node.name} to {on.name}")
        for e in found:
            on.send(self._here(eng), *e)

    def _here(self, eng: Engine) -> Place:
        """This machine's store, to copy from."""
        here = Place(".", self.root)
        here.base = str(eng.store.base)
        return here

    def _run(self, on: Place, request: dict[str, Any]) -> None:
        """Start (or join) the run on `on` and show what it prints until it ends, also if the
        connection breaks meanwhile."""
        if self.detach:
            on.agent("run", request)
            return self.tell(f"{on.name}: started; the same command shows how it is going, and fetches the result")
        offset, lost, result, begun = 0, 0.0, None, False
        self.active[request["run"]] = on
        while result is None:
            p, started = on.follow({**request, "offset": offset, "again": begun}), False
            assert p.stdout
            for line in p.stdout:
                if line.startswith(REPLY.encode()):
                    reply = json.loads(line[len(REPLY):])
                    if started:
                        result = reply
                        break
                    started, begun, lost = True, True, 0.0
                    if reply["by"] != self.by:
                        self.active.pop(request["run"], None)
                        self.tell(f"{on.name}: joined the run of {reply['by']}")
                elif started:
                    offset += len(line)
                    self.tell(f"{on.name}: {line.decode(errors='replace').rstrip()}")
            code = p.wait()
            if result is None:
                if code != LOST or not on.host:
                    raise FlowError(f"{on.name}: xflow stopped working there (exit code {code})")
                if not lost:
                    self.tell(f"warning: {on.name}: lost the connection" + ("; the run there goes on" if begun else ""))
                    lost = time.time()
                elif time.time() - lost > self.patience:
                    raise Lost(f"{on.name} can't be reached any more; the same command joins the run there")
                time.sleep(self.poll)
        self.active.pop(request["run"], None)
        if "error" in result:
            raise FlowError(f"{on.name}: {result['error']}")
        self.there |= dict.fromkeys(self.there, ["failed", "built, but couldn't be fetched; the same command tries again"])
        self.there |= result["outcomes"]

    def _interrupted(self, *_: Any) -> None:
        """Ctrl+C: stop what this command runs elsewhere, too."""
        signal.signal(signal.SIGINT, signal.default_int_handler)
        self.stopped.set()
        for w in self.places:
            w.stop()
        for run, place in list(self.active.items()):
            self.tell(f"stopping the run on {place.name} (Ctrl+C again to leave it running)")
            try:
                if not place.agent("stop", {"file": self.file, "run": run, "by": self.by})["stopped"]:
                    self.tell(f"warning: {place.name}: it doesn't stop")
            except FlowError as e:
                self.tell(f"warning: couldn't stop it: {e}")
        if self.hub and self.claimed:   # without waiting: builds here go on until this ends
            self.hub.release(self.claimed, wait=False)
        raise KeyboardInterrupt

    def _preview(self, eng: Engine, need: list[Node]) -> None:
        """Tell where `need` would come from."""
        seen: set[str] = set()

        def look(n: Node) -> None:
            if n.id in seen or n.result is not None and not n.renews:
                return
            seen.add(n.id)
            has = [(s != "here", w, s) for w, s in self._ask(n) if s] if n.rule.heavy and n.kind._xf_kind not in eng.force else []
            if has:
                _, w, s = min(has, key=lambda h: h[0])
                self.tell(f"{n.name}: would be fetched from {w.name}" if s == "here" else
                          f"{n.name}: being built {whose_build(w, s)}; would wait for it")
            else:
                left.append(n)
                for d in n.deps:
                    look(d)
        left: list[Node] = []
        for n in need:
            look(n)
        need = [n for n in need if n in left]
        if self.builders and need:
            on, _ = self._choose(eng, need, self._request(eng, need))
            self.tell(f"{on.name}: would build " + ", ".join(n.name for n in need[:5])
                + (", …" if len(need) > 5 else ""))


def me() -> str:
    """Who asks: `user@machine`."""
    return f"{getpass.getuser()}@{socket.gethostname()}"


def places(root: Path, names: str | None) -> list[Place]:
    """The machines of an option's value, `M1,M2,...`."""
    return [Place(w, Path(root).resolve()) for w in (names or "").split(",") if w]


def whose_build(place: Place, state: str) -> str:
    """Who is building what `place` says is being built, and where."""
    _, _, who, where = [*state.split(" ", 3), "", "", ""][:4]
    return f"on {place.name}" if not who else f"by {who}" + (f" on {where}" if where != "-" else "")


def attempt(fn: Callable[[], Any]) -> Any:
    """What `fn` returns, or the error it raises."""
    try:
        return fn()
    except Exception as e:
        return e


def difference(n: Node, id: str, reply: dict[str, Any]) -> str | None:
    """Why the node `id` in another machine's plan isn't `n`: the first difference below it."""
    t, reads = reply["nodes"][id], json.loads(canon(n.reads))
    if t["fp"] == n.fp and id == n.id:
        return None
    kinds = [d.kind._xf_kind for d in n.deps], [reply["nodes"][i]["kind"] for i in t["deps"]]
    if kinds[0] == kinds[1]:
        for d, i in zip(n.deps, t["deps"]):
            why = difference(d, i, reply)
            if why:
                return why
    k = n.kind._xf_kind
    for what, here, there in (("file", n.file_hashes, reply["files"][t["files"]]), ("parameter", reads, t["reads"])):
        for x in sorted(here.keys() | there.keys()):
            if x not in there or x not in here:
                return f"{k}: {what} {x} is only {'here' if x in here else 'there'}"
            if here[x] != there[x]:
                return f"{k}: {what} {x} differs" + (f": {here[x]!r} here, {there[x]!r} there" if what == "parameter" else "")
    if n.rule.code != t["code"]:
        return f"{k}: the code of rule {n.rule.name} differs"
    if kinds[0] != kinds[1]:
        return f"{k}: needs {', '.join(kinds[0]) or 'nothing'} here, {', '.join(kinds[1]) or 'nothing'} there"
    return f"{k}: its declaration differs"
