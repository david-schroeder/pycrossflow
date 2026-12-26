"""Configuration: groups, variants, params, validation, points, flattening, views, hashing."""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
import shlex
import sys
import threading
import types
import typing
from pathlib import Path, PurePath
from typing import Any, Callable, TypeVar, overload

T = TypeVar("T")
VERSION = "2.0.0b1"
SCALARS = (str, int, float, bool)
RESERVED_FIELDS = ("implies", "variant")


class FlowError(Exception):
    """Base class for pycrossflow errors."""


class ConfigError(FlowError):
    """Invalid configuration: a declaration, key, variant name or value."""


_say_lock = threading.RLock()   # Ctrl+C may come while it is held


def say(msg: str) -> None:
    """Print a progress message to stderr (one write per line, safe across threads), also from
    inside a job, whose own output goes to its log."""
    err = getattr(sys.stderr, "_xf_terminal", sys.stderr)
    with _say_lock:
        err.write(msg + "\n")
        err.flush()


def warn(msg: str) -> None:
    """Print a warning to stderr."""
    say(f"warning: {msg}")


def snake(name: str) -> str:
    """`NexysVideo` -> `nexys_video`: `_` before an uppercase letter after a lowercase letter or digit."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _json_default(o: Any) -> Any:
    if isinstance(o, PurePath):
        return str(o)
    raise TypeError(f"value {o!r} of type {type(o).__name__} is not JSON-serializable")


def canon(obj: Any) -> str:
    """Canonical JSON: sorted keys, compact separators, tuples as lists."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=_json_default)


def H(*parts: Any) -> str:
    """SHA-256 of the canonical JSON of `parts`, hex truncated to 20 characters."""
    return hashlib.sha256(canon(list(parts)).encode()).hexdigest()[:20]


def assignments(recipe: dict[str, Any]) -> str:
    """Command-line assignments (`key=v` or `key:=JSON`, shell-quoted) that give the point `recipe`."""
    def one(k: str, v: Any) -> str:
        if isinstance(v, str) and v and not set(v) & set(",*"):
            return f"{k}={v}"
        if isinstance(v, (bool, int, float)):   # parsed by the key's declared type
            return f"{k}={json.dumps(v)}"
        return f"{k}:={json.dumps(v)}"
    return " ".join(shlex.quote(one(k, v)) for k, v in recipe.items())


def suggest(word: str, choices: Any) -> str:
    """Return ' (did you mean ...?)' listing the closest matches of `word`, or ''."""
    m = difflib.get_close_matches(word, [str(c) for c in choices], n=3, cutoff=0.6)
    return f" (did you mean {' or '.join(repr(x) for x in m)}?)" if m else ""


# ---- types ------------------------------------------------------------------

def strip_optional(tp: Any) -> tuple[Any, bool]:
    """Split `X | None` into (X, True); other types into (tp, False)."""
    if typing.get_origin(tp) in (typing.Union, types.UnionType):
        args = typing.get_args(tp)
        rest = [a for a in args if a is not type(None)]
        if len(args) == 2 and len(rest) == 1:
            return rest[0], True
    return tp, False


def type_allowed(tp: Any, extra: tuple = ()) -> bool:
    """Whether `tp` is an allowed field annotation (config types plus `extra`)."""
    inner, _ = strip_optional(tp)
    origin = typing.get_origin(inner)
    if inner in SCALARS or inner in extra or inner in (list, dict) or origin is list:
        return True
    return origin is dict and typing.get_args(inner)[:1] == (str,)


def type_check(value: Any, tp: Any) -> bool:
    """Shallow check of `value` against annotation `tp` (container elements aren't checked)."""
    inner, opt = strip_optional(tp)
    if value is None:
        return opt
    base = typing.get_origin(inner) or inner
    if base in (int, float):
        ok = (int, float) if base is float else int
        return isinstance(value, ok) and not isinstance(value, bool)
    return isinstance(value, base)


def tname(tp: Any) -> str:
    """Readable name of a type annotation."""
    if isinstance(tp, type) and typing.get_origin(tp) is None:
        return tp.__name__
    return re.sub(r"\b(?:\w+\.)+(\w+)", r"\1", str(tp))


def is_container(tp: Any) -> bool:
    """Whether `tp` (optionally `| None`) is a list or dict type."""
    inner = strip_optional(tp)[0]
    return (typing.get_origin(inner) or inner) in (list, dict)


def _hints(cls: type) -> dict[str, Any]:
    try:
        return typing.get_type_hints(cls)
    except Exception as e:  # unresolvable string annotation
        raise ConfigError(f"{cls.__name__}: cannot resolve field annotations: {e}") from None


# ---- declarations -------------------------------------------------------------

class _Axis:
    """What `Axis()` makes: a params field's default and its domain."""

    def __init__(self, default: Any, values: list | Callable[[], Any]):
        self.default, self.values = default, values

    def __repr__(self) -> str:
        return f"Axis({self.default!r})"


def Axis(default: T, values: list | Callable[[], Any]) -> T:
    """A params field default with a domain: a list, or a zero-argument callable evaluated lazily.

    Typed as its default, so `isa: str = Axis("rv32imc", [...])` type-checks (like
    `dataclasses.field`).
    """
    return typing.cast(T, _Axis(default, values))


class Group:
    """Base of a selectable dimension. Direct subclasses are group roots; their subclasses are variants.

    Class keywords: `name=` (key or variant name), `default=True`, `abstract=True` (not inherited).
    """

    def __init_subclass__(cls, name: str | None = None, default: bool = False,
                          abstract: bool = False, **kw: Any) -> None:
        super().__init_subclass__(**kw)
        cls._xf = (name, default, abstract)
        if Group in cls.__bases__:
            cls._xf_root, cls._xf_members = cls, []
        else:
            cls._xf_root._xf_members.append(cls)

    @classmethod
    def variant(cls, name: str, base: type | None = None, *, default: bool = False, **values: Any) -> type:
        """Create a variant `name` programmatically, subclassing `base` (default: this class);
        `default=True` makes it the group's default."""
        base = base or cls
        clsname = "".join(p[:1].upper() + p[1:] for p in re.split(r"[_-]", name)) or "Variant"
        ns = {"__module__": base.__module__, "__qualname__": clsname, **values}
        return type(clsname, (base,), ns, name=name, default=default)


class Params:
    """Base of a namespace of fields with defaults and no variants. Class keyword: `name=`."""

    def __init_subclass__(cls, name: str | None = None, **kw: Any) -> None:
        super().__init_subclass__(**kw)
        cls._xf_name = name


class _NS:
    """Schema info for one variant or params class."""

    def __init__(self, cls: type, ns: str, name: str | None = None):
        self.cls, self.ns, self.name = cls, ns, name
        self.fields = _hints(cls)
        self.values = {f: getattr(cls, f) for f in self.fields if hasattr(cls, f)}
        self.props = {n for n in dir(cls) if isinstance(getattr(cls, n, None), property)}
        self.implies: dict[str, Any] = {}
        label = f"{cls.__name__} ({ns}={name})" if name else cls.__name__
        for f, tp in self.fields.items():
            if f.startswith("_") or f in RESERVED_FIELDS:
                raise ConfigError(f"{label}: field name {f!r} is reserved")
            if not type_allowed(tp):
                raise ConfigError(f"{label}: field {ns}.{f} has type {tname(tp)}; allowed: "
                                  "str, int, float, bool, list[...], dict[str, ...], X | None")
            v = self.values.get(f)
            if f in self.values and not isinstance(v, _Axis) and not type_check(v, tp):
                raise ConfigError(f"{label}: {ns}.{f} must be {tname(tp)}, got {v!r}")


class _Group:
    """Schema info for one group: its root class, key, variants and default."""

    def __init__(self, root: type, key: str):
        self.root, self.key = root, key
        self.variants: dict[str, _NS] = {}
        self.default: str | None = None


# ---- schema -------------------------------------------------------------------

class Schema:
    """All keys of a flow, built and validated when the project finishes loading."""

    def __init__(self, configs: list[type]):
        self.groups: dict[str, _Group] = {}
        self.params: dict[str, _NS] = {}
        self.types: dict[str, Any] = {}       # dotted field key -> annotation
        self.props: set[str] = set()          # dotted keys of derived values
        self.domains: dict[str, Any] = {}     # axis key -> list | callable
        self.byclass: dict[type, _NS] = {}
        self.root_key: dict[type, str] = {}
        self._flat: dict[Point, Config] = {}
        self._lock = threading.Lock()
        for c in configs:
            if issubclass(c, Group):
                self._add_group(c)
            else:
                self._add_params(c)
        for g in self.groups.values():
            for v in g.variants.values():
                self._check_implies(v)

    def _claim(self, key: str, what: str) -> None:
        if key in self.groups or key in self.params:
            raise ConfigError(f"duplicate config namespace {key!r} ({what})")

    def _add_group(self, root: type) -> None:
        name, dflt, abstract = root._xf
        key = name or snake(root.__name__)
        if dflt or abstract:
            raise ConfigError(f"group root {root.__name__}: default=/abstract= belong on its subclasses")
        self._claim(key, root.__name__)
        g = self.groups[key] = _Group(root, key)
        self.root_key[root] = key
        for cls in root._xf_members:
            vname, dflt, abstract = cls._xf
            if abstract:
                continue
            vname = vname or snake(cls.__name__)
            if vname in g.variants:
                raise ConfigError(f"duplicate variant name {vname!r} in group {key!r}: "
                                  f"{g.variants[vname].cls.__name__} and {cls.__name__}")
            v = g.variants[vname] = self.byclass[cls] = _NS(cls, key, vname)
            missing = [f for f in v.fields if f not in v.values]
            if missing:
                raise ConfigError(f"variant {cls.__name__} ({key}={vname}) has no value for "
                                  f"field(s): {', '.join(missing)}")
            if dflt:
                if g.default:
                    raise ConfigError(f"group {key!r} has two defaults: "
                                      f"{g.variants[g.default].cls.__name__} and {cls.__name__}")
                g.default = vname
            for f, tp in v.fields.items():
                self.types.setdefault(f"{key}.{f}", tp)
            self.props.update(f"{key}.{p}" for p in v.props)
        self.domains[key] = list(g.variants)

    def _add_params(self, cls: type) -> None:
        ns = cls._xf_name or snake(cls.__name__)
        self._claim(ns, cls.__name__)
        p = self.params[ns] = _NS(cls, ns)
        for f, tp in p.fields.items():
            if f not in p.values:
                raise ConfigError(f"params field {ns}.{f} ({cls.__name__}) needs a default")
            if isinstance(p.values[f], _Axis):
                ax = p.values[f]
                if not type_check(ax.default, tp):
                    raise ConfigError(f"{cls.__name__}: {ns}.{f} must be {tname(tp)}, got {ax.default!r}")
                p.values[f], self.domains[f"{ns}.{f}"] = ax.default, ax.values
            self.types[f"{ns}.{f}"] = tp
        self.props.update(f"{ns}.{x}" for x in p.props)

    def _check_implies(self, v: _NS) -> None:
        imp = getattr(v.cls, "implies", {})
        if not isinstance(imp, dict):
            raise ConfigError(f"{v.cls.__name__}.implies must be a dict")
        for k, val in imp.items():
            where = f"{v.cls.__name__}.implies"
            if k in self.groups:
                val = self._variant_name(k, val, where)
            elif k in self.types:
                if not type_check(val, self.types[k]):
                    raise ConfigError(f"{where}: {k} must be {tname(self.types[k])}, got {val!r}")
            else:
                raise ConfigError(f"{where}: unknown key {k!r}{suggest(k, self.keys())}")
            v.implies[k] = val

    def _variant_name(self, group: str, val: Any, where: str) -> str:
        variants = self.groups[group].variants
        if isinstance(val, type):
            ns = self.byclass.get(val)
            if ns is None or ns.ns != group:
                raise ConfigError(f"{where}: {val.__name__} is not a selectable variant of group {group!r}")
            return ns.name  # type: ignore[return-value]
        if val not in variants:
            raise ConfigError(f"{where}: unknown variant {val!r} for group {group!r}"
                              f"{suggest(str(val), variants)}; variants: {', '.join(variants)}")
        return val

    def keys(self) -> list[str]:
        """Every known key: group keys, field keys and derived-value keys."""
        return [*self.groups, *self.types, *sorted(self.props)]

    def unknown(self, key: str) -> ConfigError:
        """The error for an unknown key, suggesting the closest matches."""
        return ConfigError(f"unknown key {key!r}{suggest(key, self.keys())}")

    def settable_type(self, key: str) -> Any:
        """Annotation of a settable key (group keys are `str`); raises for others."""
        if key in self.groups:
            return str
        if key in self.types:
            return self.types[key]
        if key in self.props:
            raise ConfigError(f"{key!r} is a derived value (property) and can't be set")
        raise self.unknown(key)

    def domain(self, key: str) -> list:
        """Domain of a group key (its variant names) or an `Axis` field."""
        with self._lock:
            d = self.domains.get(key)
            if d is None:
                self.settable_type(key)
                raise ConfigError(f"{key!r} has no domain; declare it with Axis(default, values)")
            if callable(d):
                d = self.domains[key] = list(d())
            return list(d)

    # ---- points ----------------------------------------------------------------

    def point(self, assign: dict[str, Any], base: Point | None = None) -> Point:
        """Apply `assign` (group key -> variant name/class, dotted key -> value) to `base`.

        Explicit sets of `base` that are no longer valid under the new selection are dropped.
        """
        sel = dict(base.sel) if base else {}
        sets = dict(base.sets) if base else {}
        new_sets: dict[str, Any] = {}
        changed = False
        for k, v in assign.items():
            if k in self.groups:
                sel[k], changed = self._variant_name(k, v, "selection"), True
            elif "." in k:
                new_sets[k] = v
            else:
                raise self.unknown(k)
        if changed and sets:
            valid = self._valid(self._resolve(sel))
            sets = {k: v for k, v in sets.items() if k in valid}
        sets.update(new_sets)
        return Point(sel, sets)

    def _valid(self, sel: dict[str, str | None]) -> set[str]:
        keys = {f"{ns}.{f}" for ns, p in self.params.items() for f in p.fields}
        for g, n in sel.items():
            if n:
                keys.update(f"{g}.{f}" for f in self.groups[g].variants[n].fields)
        return keys

    def _above(self, sel: dict[str, str | None]) -> Callable[[_NS, _NS], bool]:
        """`above(a, b)`: selected variant a implies b's selection, directly or transitively."""
        chosen = {g: self.groups[g].variants[n] for g, n in sel.items() if n}
        edges = {v: [chosen[g] for g, n in v.implies.items() if g in chosen and chosen[g].name == n]
                 for v in chosen.values()}

        def above(a: _NS, b: _NS) -> bool:
            stack, seen = [a], set()
            while stack:
                for y in edges.get(stack.pop(), []):
                    if y is b:
                        return True
                    if y not in seen:
                        seen.add(y)
                        stack.append(y)
            return False
        return above

    @staticmethod
    def _pick(key: str, cands: list[tuple[_NS, Any]], above: Callable) -> Any:
        """Choose among implied values for `key`: the most specific implier wins."""
        for i, (a, x) in enumerate(cands):
            for b, y in cands[i + 1:]:
                if canon(x) != canon(y) and not above(a, b) and not above(b, a):
                    raise ConfigError(f"conflicting implies for {key!r}: {a.cls.__name__} sets {x!r}, "
                                      f"{b.cls.__name__} sets {y!r}")
        for a, x in cands:
            if all(canon(x) == canon(y) or above(a, b) for b, y in cands):
                return x
        raise ConfigError(f"conflicting implies for {key!r}")  # pragma: no cover

    def _resolve(self, explicit: dict[str, str]) -> dict[str, str | None]:
        """Selections: explicit > implied by a selected variant > default, iterated to a fixpoint."""
        state = {k: explicit.get(k, g.default) for k, g in self.groups.items()}
        seen = [state]
        while True:
            cands: dict[str, list] = {}
            for k, n in state.items():
                if n:
                    v = self.groups[k].variants[n]
                    for ik, iv in v.implies.items():
                        if ik in self.groups and ik not in explicit:
                            cands.setdefault(ik, []).append((v, iv))
            above = self._above(state)
            new = {k: explicit[k] if k in explicit else
                   self._pick(k, cands[k], above) if k in cands else g.default
                   for k, g in self.groups.items()}
            if new == state:
                return state
            if new in seen:
                moving = sorted(k for k in new if len({s[k] for s in seen}) > 1)
                raise ConfigError(f"implied selections form a cycle (groups {', '.join(moving)})")
            seen.append(new)
            state = new

    def flatten(self, point: Point) -> Config:
        """Flatten and validate `point` into a `Config` (memoized)."""
        cfg = self._flat.get(point)
        if cfg is not None:
            return cfg
        sel = self._resolve(point.sel)
        vals: dict[str, Any] = {}
        for ns, p in self.params.items():
            vals.update({f"{ns}.{f}": x for f, x in p.values.items()})
        chosen = {g: self.groups[g].variants[n] for g, n in sel.items() if n}
        for g, v in chosen.items():
            vals.update({f"{g}.{f}": x for f, x in v.values.items()})
        cands: dict[str, list] = {}
        for v in chosen.values():
            for k, x in v.implies.items():
                if k in vals:
                    cands.setdefault(k, []).append((v, x))
        above = self._above(sel)
        for k, c in cands.items():
            vals[k] = self._pick(k, c, above)
        for k, x in point.sets.items():
            if k not in vals:
                self.settable_type(k)  # derived value / unknown key
                raise self.invalid(k, sel)
            if not type_check(x, self.types[k]):
                raise ConfigError(f"{k} must be {tname(self.types[k])}, got {type(x).__name__} {x!r}")
            vals[k] = x
        cfg = self._flat[point] = Config(self, point, sel, copy.deepcopy(vals))
        return cfg

    def invalid(self, key: str, sel: dict[str, str | None]) -> ConfigError:
        """The error for a key that has no value under selection `sel`."""
        g = key.split(".")[0]
        if g in self.groups and (key in self.types or key in self.props):
            if not sel[g]:
                return ConfigError(f"no variant of {g!r} selected (needed for {key!r})")
            v = self.groups[g].variants[sel[g]]  # type: ignore[index]
            return ConfigError(f"{key!r} is not a field of variant {v.name!r} ({v.cls.__name__}), "
                               f"selected for {g!r}; its fields: {', '.join(v.fields) or '(none)'}")
        return self.unknown(key)


class Point:
    """Immutable recipe: explicit variant selections plus explicit field values. Hashable."""

    __slots__ = ("sel", "sets", "_key")

    def __init__(self, sel: dict[str, str] | None = None, sets: dict[str, Any] | None = None):
        self.sel = dict(sorted((sel or {}).items()))
        self.sets = copy.deepcopy(dict(sorted((sets or {}).items())))
        self._key = canon([self.sel, self.sets])

    def recipe(self) -> dict[str, Any]:
        """Selections and sets as one dict."""
        return {**self.sel, **copy.deepcopy(self.sets)}

    def __hash__(self) -> int:
        return hash(self._key)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Point) and other._key == self._key

    def __repr__(self) -> str:
        return "Point(" + ", ".join(f"{k}={v!r}" for k, v in self.recipe().items()) + ")"


class Config:
    """A flattened, validated point: the selection and a value for every valid key."""

    def __init__(self, schema: Schema, point: Point, sel: dict[str, str | None], values: dict[str, Any]):
        self.schema, self.point, self.sel, self.values = schema, point, sel, values
        self._props: dict[str, Any] = {}

    def variant(self, group: str) -> _NS:
        """The selected variant of `group`; raises if none is selected."""
        n = self.sel[group]
        if not n:
            raise ConfigError(f"no variant of {group!r} selected")
        return self.schema.groups[group].variants[n]

    def get(self, key: str) -> Any:
        """Value of a group key, field or derived value (containers are copied)."""
        if key in self.values:
            return copy.deepcopy(self.values[key])
        if key in self.schema.groups:
            return self.variant(key).name
        if key in self.schema.props:
            if key not in self._props:
                ns, _, attr = key.partition(".")
                obj = self._instance(ns)
                if not isinstance(getattr(type(obj), attr, None), property):
                    raise self.schema.invalid(key, self.sel)
                self._props[key] = getattr(obj, attr)
            return copy.deepcopy(self._props[key])
        raise self.schema.invalid(key, self.sel)

    def _instance(self, ns: str) -> Any:
        info = self.schema.params.get(ns) or self.variant(ns)
        obj = object.__new__(info.cls)
        obj.__dict__.update({f: self.get(f"{ns}.{f}") for f in info.fields})
        return obj

    def namespace(self, cls: Any) -> str:
        """Namespace for `c[cls]`; for group classes the selected variant must be a `cls`."""
        for ns, p in self.schema.params.items():
            if p.cls is cls:
                return ns
        if isinstance(cls, type) and issubclass(cls, Group) and cls is not Group:
            g = self.schema.root_key.get(cls._xf_root)
            if g is None:
                raise ConfigError(f"group {cls._xf_root.__name__} is not registered with @flow.config")
            v = self.variant(g)
            if not issubclass(v.cls, cls):
                raise ConfigError(f"c[{cls.__name__}]: the selected variant of {g!r} is {v.name!r} "
                                  f"({v.cls.__name__}), not a {cls.__name__}; restrict the rule "
                                  f"with when={cls.__name__}")
            return g
        raise ConfigError(f"{cls!r} is not a registered config class")

    def matches(self, cls: type) -> bool:
        """Whether the selected variant of `cls`'s group is `cls` or a subclass of it."""
        self.namespace(cls._xf_root)
        return issubclass(self.variant(self.schema.root_key[cls._xf_root]).cls, cls)


# ---- views --------------------------------------------------------------------

class ConfigView:
    """Untracked read access to a config: `view[Cls].field` or `view["dotted.key"]`."""

    def __init__(self, cfg: Config):
        self._cfg = cfg

    def _read(self, key: str, label: str | None = None) -> Any:
        return self._cfg.get(key)

    @overload
    def __getitem__(self, what: type[T]) -> T: ...
    @overload
    def __getitem__(self, what: str) -> Any: ...

    def __getitem__(self, what: Any) -> Any:
        if isinstance(what, str):
            return self._read(what, f"c[{what!r}]")
        self._guard(f"c[{getattr(what, '__name__', what)}]")
        return _NsView(self, self._cfg.namespace(what), what.__name__)

    def _guard(self, what: str) -> None:
        pass


class TrackedView(ConfigView):
    """A view that records each field or property read in `reads` and can be sealed."""

    def __init__(self, cfg: Config):
        super().__init__(cfg)
        self.reads: dict[str, Any] = {}
        self._sealed = False

    def _guard(self, what: str) -> None:
        if self._sealed:
            raise FlowError(f"{what} used after plan returned; call it during plan and keep the "
                            "result in a local variable for run")

    def _read(self, key: str, label: str | None = None) -> Any:
        label = label or f"c[{key!r}]"
        if self._sealed:
            raise FlowError(f"{label} (key {key!r}) read after plan returned; read it during plan "
                            f"into a local variable (x = {label}) and use x in run")
        self.reads[key] = self._cfg.get(key)
        return self._cfg.get(key)


class _NsView:
    """View of one namespace; each attribute read goes through the owning view."""

    __slots__ = ("_owner", "_ns", "_label")

    def __init__(self, owner: ConfigView, ns: str, label: str):
        object.__setattr__(self, "_owner", owner)
        object.__setattr__(self, "_ns", ns)
        object.__setattr__(self, "_label", label)

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__"):
            raise AttributeError(attr)
        return self._owner._read(f"{self._ns}.{attr}", f"c[{self._label}].{attr}")

    def __setattr__(self, attr: str, value: Any) -> None:
        raise ConfigError(f"config views are read-only (c[{self._label}].{attr})")

    def __repr__(self) -> str:
        return f"<view {self._ns}>"
