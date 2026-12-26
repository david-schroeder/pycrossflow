"""Artifacts, rules, rule selection, the plan context, deps and outcomes."""
from __future__ import annotations

import ast
import copy
import inspect
import json
import marshal
import textwrap
import time
import typing
from pathlib import Path
from typing import Any, Callable, TypeVar

from .config import (Config, ConfigError, ConfigView, FlowError, Group, H, TrackedView, assignments,
                     snake, suggest, tname, type_allowed, type_check, warn)

K = TypeVar("K", bound="Artifact")


class NotApplicable(Exception):
    """The requested artifact does not apply at this point. Data, not a crash; not cached."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Infeasible(Exception):
    """Raised by run when the artifact can't be made at this point. Cached like a result."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class CommandFailed(FlowError):
    """A command run with `sh()` exited with a nonzero status (`.returncode`; `.output`:
    the captured stdout, or None)."""

    def __init__(self, msg: str, returncode: int = 1, output: str | None = None):
        super().__init__(msg)
        self.returncode, self.output = returncode, output


class Blocked(FlowError):
    """A dependency failed, so this request can't proceed."""


class Pending(FlowError):
    """Dry run: a dynamic dependency (`.node`) would have to be built first."""

    def __init__(self, msg: str, node: Any = None):
        super().__init__(msg)
        self.node = node


class Outcome:
    """A request that produced no artifact: `.status` (n/a, infeasible, failed, blocked, pending)
    and `.reason`."""

    def __init__(self, status: str, reason: str):
        self.status, self.reason = status, reason

    def error(self) -> Exception:
        """The exception equivalent to this outcome."""
        if self.status == "n/a":
            return NotApplicable(self.reason)
        if self.status == "infeasible":
            return Infeasible(self.reason)
        return FlowError(f"{self.status}: {self.reason}")

    def __repr__(self) -> str:
        return f"Outcome({self.status!r}, {self.reason!r})"


class Artifact:
    """Base of artifact kinds. Fields are annotations; instances are built with keyword arguments.

    Kind name: snake_case class name or the `name=` class keyword. Attributes `out` (the
    artifact's directory) and `meta` (its meta.json) are reserved.
    """

    def __init_subclass__(cls, name: str | None = None, **kw: Any) -> None:
        super().__init_subclass__(**kw)
        cls._xf_kind = name or snake(cls.__name__)

    @classmethod
    def _fields(cls) -> dict[str, Any]:
        f = cls.__dict__.get("_xf_fields")
        if f is None:
            try:
                f = typing.get_type_hints(cls)
            except Exception as e:
                raise FlowError(f"artifact {cls.__name__}: cannot resolve annotations: {e}") from None
            for n, tp in f.items():
                if n in ("out", "meta") or n.startswith("_"):
                    raise FlowError(f"artifact {cls.__name__}: field name {n!r} is reserved")
                if not type_allowed(tp, (Path,)):
                    raise FlowError(f"artifact {cls.__name__}: field {n!r} has type {tname(tp)}, "
                                    "not a config type, Path, list[Path] or dict[str, Path]")
            cls._xf_fields = f
        return f

    def __init__(self, **kw: Any):
        cls, fields = type(self), self._fields()
        for k in kw:
            if k not in fields:
                raise TypeError(f"{cls.__name__}: unknown field {k!r}{suggest(k, fields)}")
        for n, tp in fields.items():
            if n in kw:
                v = kw[n]
            elif hasattr(cls, n):
                v = copy.deepcopy(getattr(cls, n))
            else:
                raise TypeError(f"{cls.__name__}: missing field {n!r}")
            if not type_check(v, tp):
                raise TypeError(f"{cls.__name__}.{n} must be {tname(tp)}, got {type(v).__name__} {v!r}")
            self.__dict__[n] = v
        self.out: Path | None = None

    @classmethod
    def _stored(cls, values: dict[str, Any]) -> Artifact:
        """An artifact from a stored build: fields it has are checked, declared defaults fill in,
        and fields it lacks (it was built before they were added) are absent: reading one raises
        MissingField. Values that no longer fit the field's type count as absent too."""
        a = object.__new__(cls)
        missing = set()
        for n, tp in cls._fields().items():
            if n in values and type_check(values[n], tp):
                a.__dict__[n] = values[n]
            elif n not in values and hasattr(cls, n):
                a.__dict__[n] = copy.deepcopy(getattr(cls, n))
            else:
                missing.add(n)
        a.out = None
        a._xf_missing = frozenset(missing)
        return a

    def __getattr__(self, name: str) -> Any:   # only for what isn't there: an absent field
        if name in self.__dict__.get("_xf_missing", ()):
            raise MissingField(self, name)
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    @property
    def meta(self) -> dict[str, Any]:
        """The artifact's meta.json as a dict (empty before it is stored)."""
        return json.loads((self.out / "meta.json").read_text()) if self.out else {}

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and fields(other) == fields(self)  # type: ignore[arg-type]

    def __repr__(self) -> str:
        return f"{type(self).__name__}({', '.join(f'{k}={v!r}' for k, v in fields(self).items())})"


def path_order(p: Path) -> list[str]:
    """Sort key giving the order of `sorted(paths)` for absolute POSIX paths, without pathlib's
    slow comparisons (thousands of files per rule add up over a sweep)."""
    return str(p).split("/")


def fields(a: Artifact) -> dict[str, Any]:
    """An artifact's declared fields and their values (those a stored build lacks left out)."""
    return {n: a.__dict__[n] for n in a._fields() if n in a.__dict__}


def missing_fields(a: Artifact) -> list[str]:
    """The declared fields a stored build lacks, because it was built before they were added."""
    return sorted(a.__dict__.get("_xf_missing", ()))


class MissingField(FlowError, AttributeError):
    """Reading a field an (outdated) stored build lacks. It is an AttributeError too, so
    `getattr(dep, "field", None)` serves a dependent that can do without it."""

    def __init__(self, a: Artifact, name: str):
        m = a.meta
        kind, point = type(a)._xf_kind, m.get("point", {})
        built = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["start"])) if m.get("start") else "earlier"
        self.artifact, self.field = a, name
        super().__init__(
            f"{kind}.{name}: this {kind} build ({m.get('id', '?')[:12]}, built {built}) has no field {name!r}; "
            f"it was built by older code of rule {m.get('rule', '?')}. Rebuild it: "
            + f"xflow get {kind} {assignments(point)}".rstrip() + f" --rebuild {kind}")


def _dump(n: Any) -> str:
    """A syntax tree as text: what `ast.dump` gives on Python 3.13, on any version. (Before 3.13
    it writes empty lists out, `type_params=[]` among them, and 3.12 ends the format of
    `f"{x:>{n}}"` with an empty string, so each version hashed differently.)"""
    if isinstance(n, ast.AST):
        const = isinstance(n, (ast.Constant, ast.MatchSingleton))   # whose value None is a value
        if isinstance(n, ast.JoinedStr):
            n = ast.JoinedStr([v for v in n.values if not isinstance(v, ast.Constant) or v.value != ""])
        return f"{type(n).__name__}(" + ", ".join(
            f"{k}={_dump(v)}" for k in n._fields for v in [getattr(n, k, None)]
            if v != [] and (v is not None or const and k == "value")) + ")"
    if isinstance(n, list):
        return "[" + ", ".join(map(_dump, n)) + "]"
    return repr(n)


def code_hash(obj: Any) -> str:
    """Hash of a function's, class's or module's source (comments, formatting, docstrings and
    the decorators of a function or class excluded), the same on every Python version. Without
    source it is the bytecode's, which isn't."""
    try:
        tree: Any = ast.parse(textwrap.dedent(inspect.getsource(obj)))
        if not inspect.ismodule(obj):
            tree = tree.body[0]
            tree.decorator_list = []
        for n in ast.walk(tree):   # docstrings don't count either
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body and \
                    isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant) and \
                    isinstance(n.body[0].value.value, str):
                n.body = n.body[1:] or [ast.Pass()]
        return H(_dump(tree))
    except (OSError, TypeError, SyntaxError, IndexError):
        if not hasattr(obj, "__code__"):
            raise FlowError(f"cannot read the source of {obj!r} (uses=)") from None
        return H(marshal.dumps(obj.__code__).hex())


class Rule:
    """A registered rule: plans one artifact kind (none for an action), optionally only where
    `when` holds."""

    def __init__(self, fn: Callable, kind: type[Artifact] | None, when: Any, version: Any,
                 sticky: bool, resources: dict[str, int], name: str, uses: Any = (), heavy: bool = False):
        if kind is not None and not (isinstance(kind, type) and issubclass(kind, Artifact)):
            raise FlowError(f"rule {name}: {kind!r} is not an Artifact subclass")
        self.fn, self.kind, self.version, self.sticky = fn, kind, version, sticky
        self.resources, self.name, self.heavy = resources, name, heavy
        self.when = list(when) if isinstance(when, (list, tuple)) else [] if when is None else [when]
        for w in self.when:
            if isinstance(w, type) and not issubclass(w, Group) or not callable(w):
                raise FlowError(f"rule {name}: when={w!r} must be a variant class or a callable")
        self.code = H(code_hash(fn), [code_hash(u) for u in uses]) if uses else code_hash(fn)

    def applies(self, cfg: Config) -> bool:
        """Evaluate `when` (untracked) at `cfg`."""
        for w in self.when:
            ok = cfg.matches(w) if isinstance(w, type) else w(ConfigView(cfg))
            if not ok:
                return False
        return True

    def describe(self) -> str:
        """`name (when=...)` for messages."""
        if not self.when:
            return self.name
        return f"{self.name} (when={', '.join(getattr(w, '__name__', repr(w)) for w in self.when)})"


class Dep:
    """Handle to an artifact declared with `c.need()`; in run it resolves to the built artifact."""

    __slots__ = ("_node",)

    def __init__(self, node: Any):
        object.__setattr__(self, "_node", node)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        r = self._node.result
        if not isinstance(r, Artifact):
            raise FlowError(f"{self!r}.{name}: the dep is not built yet; dep fields are available in "
                            "run (use c.value() to read an artifact during plan)")
        return getattr(r, name)

    def __repr__(self) -> str:
        return f"Dep({self._node.kind._xf_kind} {self._node.id[:12]})"


class Ctx(TrackedView):
    """The plan context `c`: tracked config reads plus dependency and file declarations."""

    def __init__(self, engine: Any, point: Any, cfg: Config):
        super().__init__(cfg)
        self._engine, self._point = engine, point
        self.globs: list[str] = []
        self.paths: list[Path] = []
        self.deps: list[Any] = []

    def peek(self, key: str) -> Any:
        """Untracked read, only for execution hints (threads, verbosity)."""
        self._guard("c.peek()")
        return self._cfg.get(key)

    def values(self, key: str) -> list:
        """Domain of a group key or an `Axis` field (untracked)."""
        self._guard("c.values()")
        return self._cfg.schema.domain(key)

    def need(self, kind: type[K], overrides: dict[str, Any] | None = None, /, *,
             optional: bool = False, **groups: Any) -> K:
        """Declare a dep on `kind` at this point plus overrides; returns a `Dep` typed as `kind`."""
        self._guard("c.need()")
        point = self._cfg.schema.point({**(overrides or {}), **groups}, base=self._point)
        name = getattr(kind, "_xf_kind", kind)
        try:
            node = self._engine.plan(kind, point)
        except NotApplicable as e:
            if optional:
                return None  # type: ignore[return-value]
            raise NotApplicable(f"needs {name}: {e.reason}") from None
        except (Infeasible, Blocked, Pending):
            raise
        except Exception as e:
            raise Blocked(f"needs {name}, whose plan failed: {type(e).__name__}: {e}") from e
        self.deps.append(node)
        return Dep(node)  # type: ignore[return-value]

    def value(self, kind: type[K], overrides: dict[str, Any] | None = None, /, **groups: Any) -> K:
        """Like `need`, but blocks until the artifact is built and returns it (dynamic dep)."""
        self._guard("c.value()")
        dep = self.need(kind, overrides, **groups)
        return self._engine.wait(dep._node)  # type: ignore[attr-defined]

    def files(self, *globs: str, optional: bool = False) -> list[Path]:
        """Declare source files by glob (relative to the project root); returns sorted absolute
        paths. Patterns that match nothing print a warning unless `optional`."""
        self._guard("c.files()")
        root = self._engine.root
        for g in globs:   # globs are cached for the invocation, and come sorted
            if not optional and not self._engine.glob(str(root / g)):
                warn(f"c.files(): pattern {g!r} matches nothing")
        out = list(self._engine.glob(*(str(root / g) for g in globs)))
        self.globs += globs
        if self.paths:
            have = set(self.paths)
            self.paths += [p for p in out if p not in have]
        else:
            self.paths = list(out)
        return out

    def file(self, path: str) -> Path:
        """Declare one source file (a path or glob relative to the project root) and return its
        absolute path; an error unless it matches exactly one file."""
        found = self.files(path, optional=True)
        if len(found) != 1:
            raise FlowError(f"c.file({path!r}): expected one file, found "
                            + (f"{len(found)}: {', '.join(p.name for p in found[:3])}"
                               + (", …" if len(found) > 3 else "") if found else "none"))
        return found[0]

    def skip(self, reason: str) -> typing.NoReturn:
        """Raise `NotApplicable(reason)`."""
        raise NotApplicable(reason)
