"""On-disk store: layout, locks, (de)serialization of results, failed builds and gc."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import socket
import time
import typing
from pathlib import Path, PurePath
from typing import Any, Iterator

from .config import VERSION, FlowError, strip_optional
from .rules import Artifact, Outcome, fields


def write_json(path: Path, data: Any) -> None:
    """Write JSON atomically (temp file + rename)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True, default=str))
    os.replace(tmp, path)


CHANGED = "inputs-changed"   # marks an entry built while its inputs changed
DEFAULT_DIR = "build"     # the store's folder in a project (CROSSFLOW_STORE overrides it)


class Store:
    """`<base>/store/<id>/<fp>/` entries with `latest` and `.lock` per id, plus `<base>/failed/`.

    `base` is `$CROSSFLOW_STORE` or `<root>/build`.
    """

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.base = Path(os.environ.get("CROSSFLOW_STORE") or self.root / DEFAULT_DIR).resolve()
        self.dir = self.base / "store"

    def complete(self, id: str) -> set[str]:
        """fps of the completed entries (those with result.json) of `id`."""
        return {p.parent.name for p in (self.dir / id).glob("*/result.json")}

    def changed(self, id: str) -> set[str]:
        """fps of the entries of `id` built while their inputs changed: never fresh."""
        return {p.parent.name for p in (self.dir / id).glob(f"*/{CHANGED}")}

    def latest(self, id: str) -> str | None:
        """fp of the completed build of `id` that was most recently built or used."""
        try:
            return (self.dir / id / "latest").read_text().strip()
        except OSError:
            return None

    def use(self, id: str, fp: str) -> None:
        """Make the entry (id, fp) the `latest` of `id`, if it isn't."""
        if self.latest(id) != fp:
            tmp = self.dir / id / f".latest.{os.getpid()}.tmp"
            tmp.write_text(fp)
            os.replace(tmp, self.dir / id / "latest")

    def entries(self) -> dict[str, dict[str, Any]]:
        """id -> the meta.json of its latest entry, for every stored id."""
        out = {}
        for latest in sorted(self.dir.glob("*/latest")) if self.dir.exists() else []:
            with contextlib.suppress(OSError, ValueError):
                out[latest.parent.name] = json.loads((latest.parent / latest.read_text().strip() / "meta.json").read_text())
        return out

    @contextlib.contextmanager
    def in_use(self, by_gc: bool = False) -> Iterator[None]:
        """Held by runs and actions, any number at once, from choosing entries until they are done
        with them; or by gc, which is refused while one of them holds it."""
        fd = None
        with contextlib.suppress(OSError):   # a store that can't be written has no gc either
            self.base.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.base / ".lock", os.O_RDONLY | os.O_CREAT, 0o666)
        try:
            try:
                if fd is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if by_gc else fcntl.LOCK_SH)
            except BlockingIOError:
                raise FlowError(f"the store {self.base} is in use by a build or an action; run gc when it is done") from None
            yield
        finally:
            if fd is not None:
                os.close(fd)

    @contextlib.contextmanager
    def lock(self, id: str) -> Iterator[None]:
        """Exclusive inter-process lock (flock) for `id`."""
        (self.dir / id).mkdir(parents=True, exist_ok=True)
        with open(self.dir / id / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def prepare(self, id: str, fp: str) -> Path:
        """Empty out dir for a build of (id, fp); removes debris. Call under the lock."""
        d = self.dir / id / fp
        if d.exists():
            (d / "result.json").unlink(missing_ok=True)   # first: who copies it meanwhile can tell (share/)
            shutil.rmtree(d)
        d.mkdir(parents=True)
        return d

    def load(self, kind: type[Artifact], id: str, fp: str) -> Artifact | Outcome | None:
        """The stored result of (id, fp); None if incomplete or of another kind. A build that lacks
        fields `kind` has gained since loads, with those fields absent (see Artifact._stored)."""
        d = self.dir / id / fp
        try:
            data = json.loads((d / "result.json").read_text())
            if "__infeasible__" in data:
                return Outcome("infeasible", data["__infeasible__"])
            if data["kind"] != kind._xf_kind:
                return None
            ftypes, values = kind._fields(), {}
            for k, v in data["fields"].items():
                if k in ftypes:   # fields removed since are ignored
                    with contextlib.suppress(Exception):   # undecodable: absent
                        values[k] = self._dec(v, ftypes[k], d)
            a = kind._stored(values)   # fields added since are absent (or their default)
        except Exception:
            return None
        a.out = d
        return a

    def meta(self, id: str, fp: str) -> dict[str, Any] | None:
        """meta.json of the entry (id, fp), or None."""
        try:
            return json.loads((self.dir / id / fp / "meta.json").read_text())
        except (OSError, ValueError):
            return None

    def _enc(self, v: Any, out: Path) -> Any:
        if isinstance(v, PurePath):
            p = Path(os.path.abspath(v))
            for tag, base in (("out", out), ("store", self.dir), ("root", self.root)):
                if p.is_relative_to(base):
                    return f"{tag}:{p.relative_to(base).as_posix()}"
            return f"abs:{p}"
        if isinstance(v, list):
            return [self._enc(x, out) for x in v]
        if isinstance(v, dict):
            return {k: self._enc(x, out) for k, x in v.items()}
        return v

    def _dec(self, v: Any, tp: Any, out: Path) -> Any:
        inner = strip_optional(tp)[0]
        args = typing.get_args(inner)
        if v is None:
            return v
        if inner is Path:
            tag, _, rest = v.partition(":")
            return {"out": out, "store": self.dir, "root": self.root, "abs": Path("/")}[tag] / rest
        if typing.get_origin(inner) is list and args == (Path,):
            return [self._dec(x, Path, out) for x in v]
        if typing.get_origin(inner) is dict and args[1:] == (Path,):
            return {k: self._dec(x, Path, out) for k, x in v.items()}
        return v

    def commit(self, node: Any, out: Path, result: Artifact | Outcome, t0: float) -> None:
        """Write meta.json, then result.json (the completion marker), then `latest`."""
        write_json(out / "meta.json", {
            "id": node.id, "fp": node.fp, "rule": node.rule.name, "kind": node.kind._xf_kind,
            "version": node.rule.version, "code": node.rule.code, "reads": node.reads,
            "globs": node.globs, "files": node.file_hashes,
            "deps": [{"kind": d.kind._xf_kind, "id": d.id, "fp": d.chosen_fp,
                      **({"key": d.key} if d.changed_key else {})} for d in node.deps],
            "point": node.point.recipe(), "start": t0, "seconds": round(time.time() - t0, 3),
            "host": socket.gethostname(), "pycrossflow": VERSION,
            "place": {"root": str(self.root), "store": str(self.dir), "home": os.path.expanduser("~")},
            **({"inputs_changed": node.inputs_changed, "changed_key": node.changed_key}
               if node.changed_key else {})})
        if node.changed_key:   # before result.json, so that no process ever sees it as fresh
            (out / CHANGED).touch()
        if isinstance(result, Outcome):
            res: dict[str, Any] = {"__infeasible__": result.reason}
        else:
            res = {"kind": node.kind._xf_kind, "fields": self._enc(fields(result), out)}
        write_json(out / "result.json", res)
        self.use(node.id, node.fp)

    def fail(self, node: Any, out: Path) -> Path:
        """Move a failed build's out dir to `failed/<kind>-<id>-<ts>/`."""
        dest = self.base / "failed" / f"{node.kind._xf_kind}-{node.id}-{time.strftime('%Y%m%d-%H%M%S')}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest = dest.with_name(f"{dest.name}-{time.time_ns()}")
        shutil.move(str(out), dest)
        return dest

    def work(self, name: str) -> Path:
        """An empty working directory for action `name`: `<base>/work/<name>/`."""
        d = self.base / "work" / name
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        return d

    def gc(self) -> tuple[int, int]:
        """Mark-and-sweep: keep entries reachable from `latest` via meta.json deps; clear failed/,
        work/ and runs/ (share/). Refused while a build or an action uses the store.

        Returns (kept, removed) entry counts.
        """
        with self.in_use(by_gc=True):
            return self._gc()

    def _gc(self) -> tuple[int, int]:
        keep: set[tuple[str, str]] = set()
        todo = [(p.parent.name, p.read_text().strip()) for p in self.dir.glob("*/latest")]
        while todo:
            e = todo.pop()
            if e in keep:
                continue
            keep.add(e)
            try:
                meta = json.loads((self.dir / e[0] / e[1] / "meta.json").read_text())
                todo += [(d["id"], d["fp"]) for d in meta["deps"]]
            except (OSError, ValueError, KeyError):
                pass
        removed = 0
        for d in sorted(self.dir.iterdir()) if self.dir.exists() else []:
            gone = [e for e in d.iterdir() if e.is_dir() and (d.name, e.name) not in keep]
            for e in gone:
                shutil.rmtree(e)
            removed += len(gone)
            if not any(e.is_dir() for e in d.iterdir()):
                shutil.rmtree(d)
        for d in ("failed", "work", "runs"):
            shutil.rmtree(self.base / d, ignore_errors=True)
        return sum((self.dir / i / fp).is_dir() for i, fp in keep), removed   # a dep nothing needed may be absent
