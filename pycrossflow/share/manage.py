"""`xflow runs` and `xflow gc --on`: what goes on on other machines, and cleaning up there."""
from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from .. import term
from ..config import FlowError
from ..flow import Flow
from .hub import Hub
from .place import REPLY, Place
from .queue import used
from .source import attempt, me, places


def _each(flow: Flow, names: str, fn: Callable[[Place], Any]) -> list[tuple[Place, Any]]:
    """What `fn` gives for each machine, or its error; None if it can't be reached."""
    found = places(flow.root, names)
    with ThreadPoolExecutor(max(1, len(found))) as pool:
        return list(zip(found, pool.map(lambda w: attempt(lambda: fn(w)) if w.reach() else None, found)))


def _since(t: float) -> str:
    """How long ago `t` was."""
    m = int(time.time() - t) // 60
    return f"{m // 1440}d {m // 60 % 24}h" if m >= 1440 else f"{m // 60}h {m % 60:02}m" if m >= 60 else f"{m}m"


def _want(want: list[Any]) -> str:
    kind, recipe = want[0]
    return " ".join([kind, *(f"{k}={v}" for k, v in recipe.items())]) + (f" (+{len(want) - 1})" if len(want) > 1 else "")


def runs(flow: Flow, a: argparse.Namespace) -> int:
    """Show the runs on some machines, or stop one, or print what one says."""
    asked = _each(flow, a.machines or ".", lambda w: w.agent("status", {"file": a.file}))
    if a.stop or a.log:
        hits = [(w, r) for w, s in asked if isinstance(s, dict) for r in s["runs"] if r["run"].startswith(a.stop or a.log)]
        if len(hits) != 1:
            raise FlowError(f"{len(hits) or 'no'} runs start with {a.stop or a.log}; `xflow runs {a.machines or ''}".rstrip()
                            + "` lists them")
        (w, r), = hits
        if a.stop:
            ok = w.agent("stop", {"file": a.file, "run": r["run"]})["stopped"]
            print(f"{w.name}: {r['run']} " + ("stopped" if ok else "doesn't stop"))
            return 0 if ok else 1
        p = w.follow({"file": a.file, "run": r["run"], "again": True})
        for line in p.stdout or ():
            if not line.startswith(REPLY.encode()):
                print(line.decode(errors="replace"), end="", flush=True)
        return p.wait()
    if a.json:
        print(json.dumps({w.name: s if isinstance(s, dict) else {"error": str(s or "can't be reached")} for w, s in asked}, indent=1))
    for w, s in asked if not a.json else ():
        if not isinstance(s, dict):
            print(f"{term.head(w.name)}  {term.style(str(s or 'can’t be reached'), 'bad')}")
            continue
        busy, waiting = used(s["builds"]), sum(not b["runs"] for b in s["builds"])
        print(f"{term.head(w.name)}  " + ", ".join(f"{busy.get(k, 0)}/{v} {k}" for k, v in s["caps"].items()) + " in use"
              + (f", {waiting} waiting" if waiting else ""))
        rows: list[list[term.Cell] | str] = [[(r["run"], "dim"), (r["state"], "status"), (_want(r["want"]), "label"), (r["by"], "value"),
                 (_since(r["since"]), "dim")] for r in s["runs"]]
        rows += [[("build", "dim"), ("running" if b["runs"] else "waiting", "status"), (b["label"], "label"), (b["by"], "value"),
                  (_since(b["since"]), "dim")] for b in s["builds"]]
        if rows:
            print(term.table(rows, header=["run", "state", "what", "by", "since"], indent=2))
    return 0 if all(isinstance(s, dict) for _, s in asked) else 1


def gc(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow gc` on other machines, or on a hub."""
    if a.hub:
        if a.on or a.days is None or a.days < 0:
            raise FlowError("which results are to go? `xflow gc --hub HOST:PATH --days N`: those nobody has used for N days")
        hub = Hub(a.hub, Path(flow.root).resolve(), me())
        if not hub.reach():
            return 1
        print(f"{hub.name}: {hub.clean(a.days)}")
        return 0
    if a.days is not None:
        raise FlowError("--days is for --hub")
    done = _each(flow, a.on, lambda w: w.agent("gc", {"file": a.file}))
    for w, r in done:
        print(f"{w.name}: " + (f"kept {r[0]} entries, removed {r[1]}" if isinstance(r, list) else str(r or "can't be reached")))
    return 0 if all(isinstance(r, list) for _, r in done) else 1
