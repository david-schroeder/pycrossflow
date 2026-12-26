"""What runs on a worker: `python -m pycrossflow.share.agent plan|run|stop|status|names|gc` in the
project's folder, started over ssh with a request (JSON) on stdin. Nothing stays but the runs that were asked for."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Iterator

from ..config import VERSION, FlowError
from ..engine import Engine
from ..flow import Flow, load
from ..rules import Outcome, Pending
from ..store import Store, write_json
from . import queue
from .check import named
from .place import REPLY


def _reply(data: Any) -> None:
    sys.stdout.write(REPLY + json.dumps(data, default=str) + "\n")
    sys.stdout.flush()


def plan(flow: Flow, req: dict[str, Any]) -> None:
    """Plan what is wanted, building nothing, and tell what everything would be made of."""
    if req["version"] != VERSION:
        raise FlowError(f"it has pycrossflow {VERSION}, not {req['version']}")
    eng = Engine(flow, dry=True, pins=req["pins"])
    rows = []
    for kind, recipe in req["want"]:
        try:
            n = eng.plan(kind, flow.schema().point(recipe))
            eng.decide(n)
            rows.append({"id": n.id})
        except Pending as e:   # its plan reads a result that isn't here
            rows.append({"lacks": e.node.id})
        except Exception as e:
            rows.append({"error": f"{type(e).__name__}: {e}"})
    files = {id(n.file_hashes): n.file_hashes for n in eng.graph()}   # shared by the nodes of a sweep
    _reply({"rows": rows, "files": files, "base": str(eng.store.base), "nodes": {n.id: {
        "kind": n.kind._xf_kind, "fp": n.fp, "fresh": n.status == "fresh", "code": n.rule.code, "reads": n.reads,
        "files": str(id(n.file_hashes)), "deps": [d.id for d in n.deps]} for n in eng.graph()}})


@contextlib.contextmanager
def _flock(path: Path, how: int) -> Iterator[Any]:
    with open(path, "a") as f:
        fcntl.flock(f, how)
        yield f


def running(d: Path) -> bool:
    """Whether the run with the folder `d` goes on: it holds a lock for as long as it lives."""
    try:
        with _flock(d / "lock", fcntl.LOCK_SH | fcntl.LOCK_NB):
            return False
    except BlockingIOError:
        return True


def run(flow: Flow, req: dict[str, Any]) -> None:
    """Start a run, or join it if it goes on already; print its output from `offset` on until it
    ends, then its result. It has a session of its own, so it survives a broken connection; "again"
    joins it after one, and never starts it anew."""
    d = Store(flow.root).base / "runs" / req["run"]
    d.mkdir(parents=True, exist_ok=True)
    with _flock(d.parent / ".lock", fcntl.LOCK_EX):
        if not running(d) and not req.get("again"):
            for old in ("log", "result.json"):
                (d / old).unlink(missing_ok=True)
            write_json(d / "request.json", {**req, "since": time.time()})
            with _flock(d / "lock", fcntl.LOCK_EX) as lock, open(d / "log", "a") as log:   # the run keeps both
                p = subprocess.Popen([sys.executable, "-m", "pycrossflow.share.agent", "work", str(d)], start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=[lock.fileno()])
                (d / "pid").write_text(str(p.pid))
    _reply({"by": json.loads((d / "request.json").read_text())["by"]})
    if req.get("detach"):
        return
    with open(d / "log", "rb") as out:
        out.seek(req.get("offset", 0))
        last = b"\n"
        while True:
            alive, text = running(d), out.read()
            sys.stdout.buffer.write(text)
            sys.stdout.flush()
            last = text[-1:] or last
            if not alive and not text:
                break
            time.sleep(0.2 if alive else 0)
    print(end="" if last == b"\n" else "\n")
    try:
        _reply(json.loads((d / "result.json").read_text()))
    except OSError:
        _reply({"error": "it was stopped, or the machine restarted"})


def work(d: Path) -> dict[str, Any]:
    """The run itself: what became of each wanted artifact without a result."""
    from ..cli import _summary
    signal.signal(signal.SIGINT, signal.default_int_handler)   # may have been ignored where it was started
    try:
        req = json.loads((d / "request.json").read_text())
        flow = load(req["file"])
        caps, own = dict(flow.resources), flow.hold

        @contextlib.contextmanager
        def hold(demand: dict[str, int], label: str) -> Iterator[None]:
            with queue.hold(demand, label, caps, req["by"]), own(demand, label) if own else contextlib.nullcontext():
                yield
        flow.hold = hold
        eng = Engine(flow, pins=req["pins"], force=req["force"], jobs=req["jobs"])
        with eng._using():
            nodes = [eng.plan(kind, flow.schema().point(recipe)) for kind, recipe in req["want"]]
            eng._get(nodes)
        _summary(eng)
        return {"outcomes": {n.id: [n.result.status, n.result.reason] for n in nodes if isinstance(n.result, Outcome)}}
    except KeyboardInterrupt:
        return {"error": "it was stopped"}
    except Exception as e:
        if not isinstance(e, FlowError):
            traceback.print_exc()
        return {"error": f"{type(e).__name__}: {e}"}


def status(flow: Flow, req: dict[str, Any]) -> None:
    """This machine's capacities, what is building and waiting, and this checkout's runs."""
    runs = []
    for f in sorted((Store(flow.root).base / "runs").glob("*/request.json")):
        with contextlib.suppress(OSError, ValueError):
            r, res = json.loads(f.read_text()), f.with_name("result.json")
            bad = json.loads(res.read_text()) if res.exists() else {"error": "stopped"}
            state = "running" if running(f.parent) else "failed" if bad.get("error") or any(
                s != "infeasible" for s, _ in bad["outcomes"].values()) else "done"
            runs.append({"run": r["run"], "by": r["by"], "since": r["since"], "want": r["want"], "state": state})
    _reply({"caps": flow.resources, "builds": queue.tickets(), "runs": runs})


def names(flow: Flow, req: dict[str, Any]) -> None:
    """Which of some entries are here, with the entries that they name (check.named)."""
    found = named(flow, Store(flow.root), [(i, fp) for i, fp in req["entries"]], pure=True)
    _reply([[*e, sorted(n)] for e, n in found.items()])


def gc(flow: Flow, req: dict[str, Any]) -> None:
    """`xflow gc` here."""
    _reply(Store(flow.root).gc())


def stop(flow: Flow, req: dict[str, Any]) -> None:
    """End a run (that `by` started, if given): as Ctrl+C would, then more firmly."""
    d = Store(flow.root).base / "runs" / req["run"]
    if not (d / "request.json").exists():
        return _reply({"stopped": None})
    by = json.loads((d / "request.json").read_text())["by"]
    if req.get("by", by) != by:
        return _reply({"stopped": True})
    for sig, wait in ((signal.SIGINT, 10), (signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        if not running(d):
            break
        with contextlib.suppress(ProcessLookupError):
            os.killpg(int((d / "pid").read_text()), sig)
        end = time.time() + wait
        while running(d) and time.time() < end:
            time.sleep(0.1)
    _reply({"stopped": not running(d)})


def main() -> int:
    """Run one command; errors go to stderr."""
    if sys.argv[1] == "work":
        d = Path(sys.argv[2])
        write_json(d / "result.json", work(d))
        return 0
    try:
        req = json.load(sys.stdin)
        {"plan": plan, "run": run, "stop": stop, "status": status, "names": names, "gc": gc}[sys.argv[1]](load(req["file"]), req)
        return 0
    except FlowError as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
