"""The Flow object, project loading and the Python API."""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import itertools
import os
import pkgutil
import sys
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Callable, TypeVar

from .config import ConfigError, FlowError, Group, Params, Point, Schema, is_container, suggest, tname
from .engine import Engine, Node
from .helpers import tool_version
from .rules import Artifact, Outcome, Rule

K = TypeVar("K", bound=Artifact)
C = TypeVar("C", bound=type)
_loaded: list[str] = []   # project modules imported by the previous load()
# Flow(hold=): entered around each run with its demand and a label (spec §7)
Hold = Callable[[dict[str, int], str], AbstractContextManager[Any]]


class Plan(list):
    """A dry run: the planned nodes, dependencies first, plus `.rows`, one
    `(point, node or None, artifact or Outcome)` per requested point."""

    rows: list[tuple[Point, Node | None, Any]] = []


def _ram() -> int:
    """This machine's memory in GB."""
    return max(1, round(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 2**30))


class Flow:
    """The project: config classes, artifact kinds, rules and resource capacities (by default all
    of this machine's `cpu`s, and its `ram` in GB).

    `hold(demand, label)`, if given, is a context manager entered around each build's run and
    each action's run whose demand isn't empty, e.g. to share resources between processes (§7).
    """

    def __init__(self, resources: dict[str, int] | None = None, *, hold: Hold | None = None):
        if hold is not None and not callable(hold):
            raise FlowError(f"hold= must be a callable returning a context manager, got {hold!r}")
        self.resources = {"cpu": os.cpu_count() or 1, "ram": _ram(), **(resources or {})}
        self.hold = hold
        g = sys._getframe(1).f_globals
        caller, package = g.get("__file__"), g.get("__package__") or ""
        # where the caller's top-level package is (crossflow/'s parent), or the caller's folder
        self.root = Path(caller).resolve().parents[package.count(".") + 1 if package else 0] \
            if caller else Path.cwd()
        self.rules: list[Rule] = []
        self.actions: dict[str, Rule] = {}
        self.kinds: dict[str, type[Artifact]] = {}
        self._configs: list[type] = []
        self._schema: Schema | None = None

    def config(self, cls: C) -> C:
        """Class decorator registering a group root (direct `Group` subclass) or a `Params` class."""
        if not (isinstance(cls, type) and (Group in cls.__bases__ or Params in cls.__bases__)):
            raise ConfigError(f"@flow.config expects a direct subclass of Group or Params, got {cls!r}")
        if self._schema is not None:
            raise ConfigError(f"{cls.__name__} registered after the project finished loading")
        self._configs.append(cls)
        return cls

    def schema(self) -> Schema:
        """The validated schema; built (and validated) once, when first needed."""
        if self._schema is None:
            self._schema = Schema(self._configs)
        return self._schema

    def rule(self, kind: type[Artifact], *, when: Any = None, version: Any = 0, sticky: bool = False,
             resources: dict[str, int] | None = None, name: str | None = None,
             uses: list[Any] = (), heavy: bool = False) -> Callable:  # type: ignore[assignment]
        """Decorator registering a rule function that plans `kind` (see spec §4.2). `heavy`: its
        results are worth fetching from other machines (`--workers`)."""
        def deco(fn: Callable) -> Callable:
            r = Rule(fn, kind, when, version, sticky, dict({"cpu": 1} if resources is None else resources),
                     name or fn.__qualname__, uses, heavy)
            self._check_resources(f"rule {r.name}", r.resources)
            if any(x.name == r.name for x in self.rules):
                raise FlowError(f"duplicate rule name {r.name!r} (rules are named after their "
                                "function; pass name= to tell them apart)")
            other = self.kinds.get(kind._xf_kind)
            if other is not None and other is not kind:
                raise FlowError(f"kind name {kind._xf_kind!r} is used by {other.__name__} and {kind.__name__}")
            kind._fields()
            self.kinds[kind._xf_kind] = kind
            self.rules.append(r)
            return fn
        return deco

    def action(self, fn: Callable | None = None, *, when: Any = None,
               resources: dict[str, int] | None = None, name: str | None = None) -> Callable:
        """Decorator registering an action: a rule without an artifact (spec §4.8).

        Its plan declares deps like a rule's; its `run(work)` runs in the calling thread once
        they are built, with an empty working directory. Nothing is stored. `resources` go to
        the flow's `hold` only: the executor doesn't schedule actions.
        """
        def deco(fn: Callable) -> Callable:
            a = Rule(fn, None, when, 0, False, dict(resources or {}), name or fn.__name__)
            self._check_resources(f"action {a.name}", a.resources)
            if a.name in self.actions:
                raise FlowError(f"duplicate action name {a.name!r}")
            self.actions[a.name] = a
            return fn
        return deco(fn) if fn else deco

    def _check_resources(self, owner: str, resources: dict[str, int]) -> None:
        for res in resources:
            if res not in self.resources:
                raise FlowError(f"{owner}: unknown resource {res!r}{suggest(res, self.resources)}")

    def action_named(self, name: str) -> Rule:
        """The action called `name`."""
        if name not in self.actions:
            hint = f"; {name!r} is a kind, use `xflow get {name}`" if name in self.kinds else ""
            raise FlowError(f"unknown action {name!r}{suggest(name, self.actions)}{hint}; "
                            f"actions: {', '.join(self.actions) or '(none)'}")
        return self.actions[name]

    def kind(self, k: str | type[K]) -> type[K]:
        """Resolve a kind name or class to a registered kind."""
        if isinstance(k, str) and k in self.kinds:
            return self.kinds[k]  # type: ignore[return-value]
        if not isinstance(k, str) and self.kinds.get(getattr(k, "_xf_kind", None)) is k:
            return k
        if k in self.actions or any(a.fn is k for a in self.actions.values()):
            raise FlowError(f"{getattr(k, '__name__', k)!r} is an action; actions can't be dependencies")
        if isinstance(k, str):
            raise FlowError(f"unknown kind {k!r}{suggest(k, self.kinds)}; kinds: {', '.join(self.kinds)}")
        raise FlowError(f"no rule produces {getattr(k, '__name__', k)!r}")

    def rules_for(self, kind: type[Artifact]) -> list[Rule]:
        """Rules producing `kind`."""
        return [r for r in self.rules if r.kind is kind]

    def expand(self, spec: dict[str, Any] | None) -> tuple[list[Point], list[str]]:
        """Expand a sweep spec into validated points; also return the swept keys.

        `"*"` sweeps a domain; a list sweeps a group key or scalar field (list and dict
        fields take the value as is); anything else is a single value.
        """
        s = self.schema()
        keys, choices, swept = [], [], []
        for k, v in (spec or {}).items():
            if isinstance(v, str) and v == "*":
                vals = s.domain(k)
            elif isinstance(v, list) and not (k in s.types and is_container(s.types[k])):
                vals = v
            else:
                vals = [v]
            keys.append(k)
            choices.append(vals)
            if len(vals) > 1 or v == "*":
                swept.append(k)
        points = [s.point(dict(zip(keys, combo))) for combo in itertools.product(*choices)]
        for p in points:
            s.flatten(p)  # validate every point before planning starts
        return points, swept

    def sweep(self, kind: str | type[K], spec: dict[str, Any] | None = None,
              **opts: Any) -> list[tuple[Point, K | Outcome]]:
        """Build `kind` at every point of `spec`; one (point, artifact or Outcome) per point.

        Options: `stale=`, `force=`, `jobs=`.
        """
        points, _ = self.expand(spec)
        return [(p, r) for p, _, r in Engine(self, **opts).run(kind, points)]

    def get(self, kind: str | type[K], overrides: dict[str, Any] | None = None, **opts: Any) -> K:
        """Build `kind` at one point and return it; raises if it is n/a, infeasible or failed."""
        p = self.schema().point(overrides or {})
        self.schema().flatten(p)
        ((_, _, r),) = Engine(self, **opts).run(kind, [p])
        if isinstance(r, Outcome):
            raise r.error()
        return r

    def plan(self, kind: str | type[K], spec: dict[str, Any] | None = None, **opts: Any) -> Plan:
        """Dry run: all nodes (dependencies first) with `.status` and planned `.action`; `.rows`
        gives the result or Outcome (with its reason) of every requested point."""
        points, _ = self.expand(spec)
        eng = Engine(self, dry=True, **opts)
        rows = eng.run(kind, points)
        plan = Plan(eng.graph())
        plan.rows = rows
        return plan

    def describe(self) -> dict[str, Any]:
        """The whole flow as JSON-compatible data: what `xflow ls` shows, plus docstrings."""
        s = self.schema()

        def doc(o: Any) -> str:
            return inspect.cleandoc(o.__dict__.get("__doc__") or "")

        def rule(r: Rule) -> dict[str, Any]:
            return {"name": r.name, "module": r.fn.__module__, "doc": inspect.getdoc(r.fn) or "",
                    "when": [getattr(w, "__name__", repr(w)) for w in r.when],
                    **({"kind": r.kind._xf_kind, "sticky": r.sticky, "heavy": r.heavy} if r.kind else {}),
                    "resources": r.resources}
        return {
            "groups": {k: {"doc": doc(g.root), "default": g.default,
                           "fields": {key[len(k) + 1:]: tname(t) for key, t in s.types.items()
                                      if key.startswith(k + ".")},
                           "variants": {n: {"doc": doc(v.cls), "values": v.values}
                                        for n, v in g.variants.items()}}
                       for k, g in s.groups.items()},
            "params": {ns: {"doc": doc(p.cls), "fields": {
                f: {"type": tname(t), "default": p.values[f],
                    **({"domain": s.domain(f"{ns}.{f}")} if f"{ns}.{f}" in s.domains else {})}
                for f, t in p.fields.items()}} for ns, p in s.params.items()},
            "derived": sorted(s.props),
            "kinds": {n: {"doc": doc(k), "fields": {f: tname(t) for f, t in k._fields().items()}}
                      for n, k in self.kinds.items()},
            "rules": [rule(r) for r in self.rules],
            "actions": [rule(a) for a in self.actions.values()],
            "resources": dict(self.resources)}

    def do(self, name: str, overrides: dict[str, Any] | None = None, *, dry: bool = False,
           **opts: Any) -> Any:
        """Run action `name` at one point: build what it needs, then return what its run
        returns. With `dry=True`, return the Plan of what it needs instead.

        Options: `stale=`, `force=`, `jobs=`.
        """
        action, p = self.action_named(name), self.schema().point(overrides or {})
        self.schema().flatten(p)
        eng = Engine(self, dry=dry, **opts)
        run = eng.action(action, p)
        if dry:
            return Plan(eng.graph())
        return run(eng.store.work(action.name))


def find_project(start: Path | None = None) -> Path:
    """Find crossflow.py or crossflow/__init__.py by walking up from `start` (default: cwd)."""
    d = (start or Path.cwd()).resolve()
    for c in [d, *d.parents]:
        for p in (c / "crossflow.py", c / "crossflow/__init__.py"):
            if p.is_file():
                return p
    raise FlowError("no crossflow.py or crossflow/ package found in the current directory or "
                    "its parents (use -f PATH)")


def _from_python_installation(module: Any) -> bool:
    f = getattr(module, "__file__", None)
    prefixes = {sys.prefix, sys.base_prefix, sys.exec_prefix}
    return f is None or any(Path(f).resolve().is_relative_to(Path(p).resolve()) for p in prefixes)


def load(path: str | os.PathLike | None = None) -> Flow:
    """Import the project (found by walking up, or `path`) and return its `flow`.

    The project is a file `crossflow.py` or a package `crossflow/`, whose submodules are all
    imported. Modules the previous load() imported (except from the Python installation)
    are imported afresh. The current directory changes to the project root, so relative
    paths in the project (such as Axis domains) resolve against it.
    """
    p = Path(path).resolve() if path else find_project()
    p = p / "__init__.py" if p.is_dir() else p
    if not p.is_file():
        raise FlowError(f"project file {p} not found")
    package = p.name == "__init__.py"
    root = p.parent.parent if package else p.parent
    for m in _loaded:
        sys.modules.pop(m, None)
    tool_version.cache_clear()
    before = set(sys.modules)
    os.chdir(root)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location(
        "crossflow", p, submodule_search_locations=[str(p.parent)] if package else None)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules["crossflow"] = mod
    try:
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        for info in pkgutil.walk_packages([str(p.parent)], "crossflow.") if package else []:
            importlib.import_module(info.name)
    finally:
        _loaded[:] = [m for m in set(sys.modules) - before
                      if not _from_python_installation(sys.modules[m])]
    flow = getattr(mod, "flow", None)
    if not isinstance(flow, Flow):
        raise FlowError(f"{p} must define a module-level `flow = Flow(...)`")
    flow.root = root
    flow.schema()
    return flow
