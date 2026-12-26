"""One machine's capacities (cpu, ram, licences), shared by the runs that others started there:
who comes first builds first. Each build waiting or running has a ticket, a file that it holds a
lock on, so nothing is left to clean up when one dies."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any, Iterator

from ..config import say

# for all users of the machine; not $TMPDIR, which differs between shells
DIR = Path(os.environ.get("XFLOW_QUEUE", "/tmp/xflow-queue")).absolute()


@contextlib.contextmanager
def _tickets() -> Iterator[dict[str, dict[str, Any]]]:
    """The tickets by file name, oldest first; nobody else reads or changes any meanwhile."""
    if not DIR.exists():
        with contextlib.suppress(FileExistsError):
            DIR.mkdir(parents=True)
            DIR.chmod(0o1777)
    lock = DIR / "lock"
    with contextlib.suppress(FileExistsError):
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL, 0o644))
    fd = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        found = {}
        for p in sorted(DIR.glob("ticket-*")):
            with contextlib.suppress(OSError, ValueError), open(p) as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    p.unlink()   # its process is gone
                except BlockingIOError:
                    found[p.name] = json.load(f)
        yield found
    finally:
        os.close(fd)


def tickets() -> list[dict[str, Any]]:
    """What is waiting and running on this machine: `demand`, `label`, `by`, `since`, `runs`."""
    with _tickets() as found:
        return list(found.values())


def used(found: list[dict[str, Any]]) -> dict[str, int]:
    """What the running ones of these tickets take of each resource."""
    sums: dict[str, int] = {}
    for t in found:
        for k, v in t["demand"].items() if t["runs"] else ():
            sums[k] = sums.get(k, 0) + v
    return sums


@contextlib.contextmanager
def hold(demand: dict[str, int], label: str, caps: dict[str, int], by: str) -> Iterator[None]:
    """Wait until `demand` is free and everything that came earlier has started; take it until done."""
    ticket: dict[str, Any] = {"demand": {k: min(v, caps[k]) for k, v in demand.items()}, "label": label, "by": by,
              "since": time.time(), "runs": False}
    path = DIR / f"ticket-{time.time_ns()}-{os.getpid()}-{id(ticket)}"

    def write() -> None:
        f.seek(0)
        f.truncate()
        f.write(json.dumps(ticket))
        f.flush()
    with _tickets():
        f = open(path, "x")
        path.chmod(0o644)
        fcntl.flock(f, fcntl.LOCK_EX)
        write()
    try:
        told = False
        while True:
            with _tickets() as found:
                first = next((n for n, t in found.items() if not t["runs"]), path.name) == path.name
                now = used(list(found.values()))
                if first and all(now.get(k, 0) + v <= caps[k] for k, v in ticket["demand"].items()):
                    ticket["runs"] = True
                    write()
                    break
            if not told:
                told = True
                busy = ", ".join(f"{now[k]} of {caps[k]} {k}" for k in ticket["demand"] if now.get(k))
                say(f"{label}: waiting for its turn" + (f" ({busy} in use)" if busy else ""))
            time.sleep(0.5)
        yield
    finally:
        with contextlib.suppress(OSError):
            path.unlink()
        f.close()
