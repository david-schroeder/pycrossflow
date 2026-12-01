"""Command-line front end: `xflow get | show | ls | gc`."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import typing
from pathlib import Path
from typing import Any

from .config import ConfigError, FlowError, Schema, is_container, strip_optional, tname
from .engine import Engine, Node
from .flow import Flow, load
from .rules import Artifact, Blocked, Infeasible, NotApplicable, Outcome, fields
from .store import Store

_CWD = os.getcwd()


def parse_value(text: str, tp: Any, key: str) -> Any:
    """Parse CLI text according to a field's declared type (str fields take the raw text)."""
    inner = strip_optional(tp)[0]
    base = typing.get_origin(inner) or inner
    try:
        if base is str:
            return text
        if base is bool:
            t = text.lower()
            if t in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                return t in ("1", "true", "yes", "on")
            raise ValueError(text)
        if base in (int, float):
            return base(text)
        return json.loads(text)
    except ValueError:
        raise ConfigError(f"{key}: cannot parse {text!r} as {tname(tp)}") from None


def parse_assignments(schema: Schema, items: list[str]) -> dict[str, Any]:
    """Turn `key=v`, `key=a,b`, `key=*` and `key:=JSON` into a sweep spec for `Flow.expand`."""
    spec: dict[str, Any] = {}
    for item in items:
        key, sep, text = item.partition("=")
        literal = key.endswith(":")
        key = key[:-1] if literal else key
        if not sep or not key:
            raise ConfigError(f"expected KEY=VALUE or KEY:=JSON, got {item!r}")
        if key in spec:
            raise ConfigError(f"{key!r} is assigned twice")
        tp = schema.settable_type(key)
        container = is_container(tp)
        if literal:
            try:
                v = json.loads(text)
            except ValueError:
                raise ConfigError(f"{key}: invalid JSON {text!r}") from None
            spec[key] = v if container else [v]
        elif text == "*":
            spec[key] = "*"
        elif container:
            spec[key] = parse_value(text, tp, key)
        else:
            spec[key] = [parse_value(t, tp, key) for t in text.split(",")]
    return spec


def _rel(p: Any) -> str:
    return os.path.relpath(p, _CWD)


def _fmt(v: Any) -> str:
    return v if isinstance(v, str) else json.dumps(v)


def _status(node: Node | None, res: Any, dry: bool) -> str:
    if node is None or isinstance(res, Outcome) and res.status != "pending":
        return res.status
    return f"{node.status} -> {node.action}" if dry else node.final()


@contextlib.contextmanager
def _results_only_on_stdout() -> Any:
    """While jobs run, send whatever writes to file descriptor 1 (tools, notcl) to stderr."""
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(2, 1)
    try:
        yield
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)


def _table(rows: list[list[str]]) -> str:
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w[i]) for i, c in enumerate(r)).rstrip() for r in rows)


def _graph(eng: Engine) -> None:
    print(_table([["kind", "id", "status", "point"]] + [
        [n.kind._xf_kind, n.id[:12], _status(n, n.result, True), str(n.point)] for n in eng.graph()]))


def _summary(eng: Engine) -> list[Node]:
    """Print the build summary to stderr; return the failed or blocked nodes."""
    counts = {s: sum(n.final() == s for n in eng.graph())
              for s in ("built", "fresh", "reused", "infeasible", "failed", "blocked")}
    print("summary: " + ", ".join(f"{v} {k}" for k, v in counts.items() if v or k == "built"),
          file=sys.stderr)
    bad = [n for n in eng.graph() if n.final() in ("failed", "blocked")]
    for n in bad:
        print(f"  {n.final()}: {n.name}: {n.result.reason}", file=sys.stderr)  # type: ignore[union-attr]
    return bad


def cmd_get(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow get`: build (or with --dry, plan) KIND at every requested point."""
    kind = flow.kind(a.kind)
    points, swept = flow.expand(parse_assignments(flow.schema(), a.assign))
    force = [k for k in (a.force or "").split(",") if k]
    eng = Engine(flow, stale=a.stale, force=force, jobs=a.jobs, dry=a.dry)
    with _results_only_on_stdout():
        rows = eng.run(kind, points)
    if a.dry:
        _graph(eng)
        print()
    if a.json:
        print(json.dumps([{"point": p.recipe(), "status": _status(n, r, a.dry),
                           **({"path": str(r.out), "fields": fields(r)} if isinstance(r, Artifact)
                              else {"reason": r.reason})} for p, n, r in rows], indent=1, default=str))
    else:
        print(_table([[*swept, "status", "path"]] + [
            [_fmt(p.recipe()[k]) for k in swept] + [_status(n, r, a.dry),
                                                    _rel(r.out) if isinstance(r, Artifact) else r.reason]
            for p, n, r in rows]))
    if a.link and not a.dry:
        d = Path(a.link)
        d.mkdir(parents=True, exist_ok=True)
        for p, _, r in rows:
            if isinstance(r, Artifact):
                name = ",".join(f"{k}={_fmt(p.recipe()[k])}" for k in swept).replace("/", "_")
                link = d / (name or kind._xf_kind)
                if link.is_symlink():
                    link.unlink()
                link.symlink_to(r.out)
    bad = [] if a.dry else _summary(eng)
    bad_rows = [r for _, n, r in rows if n is None and r.status in ("failed", "blocked")]
    return 1 if bad or bad_rows else 0


def cmd_do(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow do`: build what an action needs, then run it (with --dry, show the plan)."""
    action = flow.action_named(a.action)
    points, swept = flow.expand(parse_assignments(flow.schema(), a.assign))
    if len(points) != 1:
        raise FlowError(f"an action takes one point, got {len(points)} (swept: {', '.join(swept)})")
    eng = Engine(flow, stale=a.stale, force=[k for k in (a.force or "").split(",") if k],
                 jobs=a.jobs, dry=a.dry)
    try:
        with _results_only_on_stdout():
            run = eng.action(action, points[0])
    except (NotApplicable, Infeasible, Blocked) as e:
        status = {NotApplicable: "n/a", Infeasible: "infeasible"}.get(type(e), "blocked")
        if not a.dry:
            _summary(eng)
        print(f"{status}: {e}; action {action.name} did not run", file=sys.stderr)
        return 1
    if a.dry:
        _graph(eng)
        return 0
    if eng.graph():
        _summary(eng)
    run(eng.store.work(action.name))
    return 0


def _tree(n: Node, depth: int) -> None:
    for d in n.deps:
        print("  " * depth + f"{d.name}  {_status(d, d.result, True)}")
        _tree(d, depth + 1)


def cmd_show(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow show`: id, fp, status, reads, dep tree, fields and paths, without building."""
    kind = flow.kind(a.kind)
    points, _ = flow.expand(parse_assignments(flow.schema(), a.assign))
    with _results_only_on_stdout():
        rows = Engine(flow, dry=True).run(kind, points)
    for p, n, r in rows:
        print(f"point:  {p}")
        if n is None:
            print(f"status: {r.status}: {r.reason}\n")
            continue
        print(f"rule:   {n.rule.name}\nid:     {n.id}\nfp:     {n.fp}\nstatus: {_status(n, r, True)}")
        print("reads:" + "".join(f"\n  {k} = {v!r}" for k, v in n.reads.items()))
        if n.file_hashes:
            print("files:" + "".join(f"\n  {f}  {h}" for f, h in n.file_hashes.items()))
        if isinstance(r, Artifact):
            print(f"path:   {_rel(r.out)}")
            print("fields:" + "".join(f"\n  {k} = {v!r}" for k, v in fields(r).items()))
        elif isinstance(r, Outcome):
            print(f"reason: {r.reason}")
        print("deps:")
        _tree(n, 1)
        print()
    return 0


def cmd_ls(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow ls`: groups, params, kinds, rules and actions by module, resources (--json: all)."""
    d = flow.describe()
    if a.json:
        print(json.dumps(d, indent=1))
        return 0
    print("groups:")
    for k, g in d["groups"].items():
        print(f"  {k}")
        for name, v in g["variants"].items():
            vals = ", ".join(f"{f}={x!r}" for f, x in v["values"].items())
            print(f"    {name}{' (default)' if name == g['default'] else ''}{': ' + vals if vals else ''}")
    print("params:")
    for ns, p in d["params"].items():
        for f, x in p["fields"].items():
            dom = f"  domain: {x['domain']}" if "domain" in x else ""
            print(f"  {ns}.{f}: {x['type']} = {x['default']!r}{dom}")
    if d["derived"]:
        print("derived:\n" + "\n".join(f"  {k}" for k in d["derived"]))
    print("kinds:")
    for name, k in d["kinds"].items():
        print(f"  {name}: " + ", ".join(f"{f}: {t}" for f, t in k["fields"].items()))
    for title in ("rules", "actions"):
        modules: dict[str, list] = {}
        for r in d[title]:
            modules.setdefault(r["module"], []).append(r)
        if modules:
            print(f"{title}:")
        for m, rs in modules.items():
            print(f"  {m}")
            for r in rs:
                when = f" (when={', '.join(r['when'])})" if r["when"] else ""
                res = ", ".join(f"{k}={v}" for k, v in r.get("resources", {}).items())
                print(f"    {r['name']}{when}" + (f" -> {r['kind']}{'  sticky' if r['sticky'] else ''}"
                                                  f"  [{res}]" if "kind" in r else ""))
    print("resources: " + ", ".join(f"{k}={v}" for k, v in d["resources"].items()))
    return 0


def cmd_gc(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow gc`: mark-and-sweep the store from all `latest` entries."""
    kept, removed = Store(flow.root).gc()
    print(f"gc: kept {kept} entries, removed {removed}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point of the `xflow` command."""
    def common(default: Any) -> argparse.ArgumentParser:
        p = argparse.ArgumentParser(add_help=False)
        p.add_argument("-f", dest="file", metavar="PATH", default=default,
                       help="project file (default: crossflow.py found walking up)")
        return p
    ap = argparse.ArgumentParser(prog="xflow", parents=[common(None)],
                                 description="pycrossflow: parameter-space design flows")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, target, help_ in (("get", "kind", "build artifacts"), ("show", "kind", "inspect one artifact"),
                                ("do", "action", "build what an action needs, then run it")):
        p = sub.add_parser(name, parents=[common(argparse.SUPPRESS)], help=help_)
        p.add_argument(target)
        p.add_argument("assign", nargs="*", help="group=variant, key=v, key=a,b, key=*, key:=JSON")
    for g in (sub.choices["get"], sub.choices["do"]):
        g.add_argument("--dry", action="store_true", help="show the plan without building")
        g.add_argument("--stale", choices=("auto", "reuse", "rebuild"), default="auto")
        g.add_argument("--force", metavar="K1,K2", help="rebuild these kinds even when fresh")
        g.add_argument("-j", dest="jobs", type=int, help="cpu capacity")
    g = sub.choices["get"]
    g.add_argument("--link", metavar="DIR", help="symlink results to DIR/<k=v,...>")
    g.add_argument("--json", action="store_true", help="print results as JSON")
    sub.add_parser("ls", parents=[common(argparse.SUPPRESS)], help="list the project's declarations"
                   ).add_argument("--json", action="store_true", help="everything, as JSON")
    sub.add_parser("gc", parents=[common(argparse.SUPPRESS)], help="remove unreachable store entries")
    a = ap.parse_args(argv)
    global _CWD
    _CWD = os.getcwd()
    if getattr(a, "link", None):
        a.link = os.path.abspath(a.link)
    try:
        flow = load(a.file and os.path.abspath(a.file))
        return {"get": cmd_get, "show": cmd_show, "do": cmd_do, "ls": cmd_ls, "gc": cmd_gc}[a.cmd](flow, a)
    except FlowError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted; unfinished builds are discarded on the next run", file=sys.stderr)
        return 130
    finally:
        os.chdir(_CWD)


if __name__ == "__main__":
    sys.exit(main())
