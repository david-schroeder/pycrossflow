"""`xflow check`: absolute paths left in stored results, which keep them from being used elsewhere."""
from __future__ import annotations

import mmap
import os
import re
from pathlib import Path, PurePath
from typing import Any, Iterable, Iterator, NamedTuple

from ..flow import Flow
from ..rules import Artifact, fields
from ..store import Store

SAME_EVERYWHERE = ("/nix/store/",)   # paths that name their contents: the same on every machine
PACKED = {b"PK\x03\x04": "zip", b"\x1f\x8b": "gzip", b"\xfd7zXZ": "xz", b"\x28\xb5\x2f\xfd": "zstd", b"BZh": "bzip2",
          b"7z\xbc\xaf": "7z"}


class Found(NamedTuple):
    """An absolute path in a result: `where` (field or file, with the line in a text file), the
    `path` itself, and how many such paths are there (`count`)."""
    where: str
    path: str
    count: int = 1   # type: ignore[assignment]   # (hides tuple.count)


def _leaves(v: Any) -> Iterator[Any]:
    if isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _leaves(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from _leaves(x)
    else:
        yield v


class Checker:
    """Searches artifacts for paths into a machine's project (`root`), its store (`base`) and the
    user's home directory there (default: here), and notes which entries they name (`refs`)."""

    entry = re.compile(rb"/([0-9a-f]{20})/([0-9a-f]{20})(?![0-9a-f])")

    def __init__(self, root: Path, base: Path, home: str | None = None):
        self.refs: set[tuple[str, str]] = set()
        self.store = (base / "store").resolve()
        self.inside = (root.resolve(), self.store)
        # longest first, as `root` as given (a symlink, say) and as it is; none matches `soc2` for `soc`
        places = sorted({os.path.abspath(p) for p in (root, root.resolve(), base, base.resolve())}, key=len, reverse=True)
        home = os.path.join(home or os.path.expanduser("~"), "")
        self.rx = re.compile(b"(?:" + b"|".join(re.escape(os.fsencode(p)) for p in places) + rb")(?![\w.-])"
                             + (b"|" + re.escape(os.fsencode(home)) if home != "/" else b""))

    def artifact(self, a: Artifact) -> tuple[list[Found], list[str]]:
        """What the fields of `a`, and the files of its own they point to, hold; and those of its
        files that are compressed, so can't be searched."""
        found: list[Found] = []
        packed: list[str] = []
        files: dict[Path, None] = {}
        for name, v in fields(a).items():
            hits = []
            for x in _leaves(v):
                if isinstance(x, PurePath):   # stored relative, unless it points out of project and store
                    p = Path(x)
                    self._note(os.fsencode(p))
                    if p.is_relative_to(a.out):
                        files |= dict.fromkeys(self._files(p))
                    elif not any(p.is_relative_to(d) for d in self.inside) and not str(p).startswith(SAME_EVERYWHERE):
                        hits.append(str(p))
                elif isinstance(x, str):
                    text = x.encode(errors="surrogateescape")
                    self._note(text)
                    hits += [self._path(text, m.start()) for m in self.rx.finditer(text)]
            if hits:
                found.append(Found(f"field {name}", hits[0], len(hits)))
        for f in files:
            name = f.relative_to(a.out).as_posix()
            if f.is_symlink():
                to = os.readlink(f)
                self._note(os.fsencode(to))
                if os.path.isabs(to) and not to.startswith(SAME_EVERYWHERE):
                    found.append(Found(f"{name} (symlink)", to))
            elif f.is_file() and f.stat().st_size:
                with open(f, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as m:
                    if any(m[:len(k)] == k for k in PACKED):
                        packed.append(name)
                        continue
                    self._note(m)
                    at = [x.start() for x in self.rx.finditer(m)]
                    if at:
                        line = m[:at[0]].count(b"\n") + 1
                        kind = "binary" if b"\0" in m[:8192] else f"line {line}"
                        found.append(Found(f"{name} ({kind})", self._path(m, at[0]), len(at)))
        return found, packed

    def _note(self, data: Any) -> None:
        self.refs |= {(i.decode(), fp.decode()) for i, fp in self.entry.findall(data)}

    @staticmethod
    def _files(p: Path) -> Iterator[Path]:
        """`p`, or what is below it if it is a directory (symlinks as they are, not followed)."""
        if p.is_symlink() or not p.is_dir():
            yield p
            return
        for d, dirs, names in os.walk(p):
            yield from (Path(d, n) for n in sorted(names) if n not in ("result.json", "meta.json", "crossflow.log"))
            yield from (q for q in (Path(d, n) for n in dirs) if q.is_symlink())

    @staticmethod
    def _path(data: Any, start: int) -> str:
        """The path that starts at `start`: up to a character that rarely belongs to one."""
        m = re.match(rb"[^\s\0\"'<>|;,:(){}\[\]]+", data[start:start + 300])
        return os.fsdecode(m.group()) if m else ""


def look(flow: Flow, store: Store, id: str, fp: str) -> tuple[list[Found], set[tuple[str, str]]]:
    """For an entry here: the paths in it of the machine that built it, where there is nothing
    here; and the other entries that it names."""
    meta = store.meta(id, fp) or {}
    a = store.load(flow.kind(meta["kind"]), id, fp) if meta else None
    if not isinstance(a, Artifact):
        return [], set()
    p = meta.get("place") or {"root": store.root, "store": store.dir, "home": None}
    c = Checker(Path(p["root"]), Path(p["store"]).parent, p["home"])
    return [f for f in c.artifact(a)[0] if not os.path.exists(f.path)], c.refs - {(id, fp)}


def named(flow: Flow, store: Store, entries: Iterable[tuple[str, str]],
          pure: bool = False) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Those of `entries` that are here, and the entries that they name, all the way down: each with
    those it names itself. What is named comes first. `pure`: without those whose inputs changed
    while they were built, and those that name one."""
    found: dict[tuple[str, str], set[tuple[str, str]]] = {}
    seen: set[tuple[str, str]] = set()
    impure: set[tuple[str, str]] = set()

    def visit(e: tuple[str, str]) -> None:
        if e in seen or e[1] not in store.complete(e[0]):
            return
        seen.add(e)
        names = look(flow, store, *e)[1]
        for n in names:
            visit(n)
        if pure and (e[1] in store.changed(e[0]) or names & impure):
            impure.add(e)
        else:
            found[e] = names & found.keys()
    for e in entries:
        visit(e)
    return found
