"""Command-line front end: `xflow get | show | do | ls | gc | web`."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import typing
from pathlib import Path
from typing import Any

from . import term
from .config import ConfigError, FlowError, Schema, assignments, is_container, strip_optional, suggest, tname
from .engine import Engine, Node
from .flow import Flow, load
from .rules import Artifact, Blocked, Infeasible, NotApplicable, Outcome, fields, missing_fields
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


def rebuild_option(a: argparse.Namespace) -> argparse.Namespace:
    """Tidy `--rebuild`: its list of kinds is optional, so argparse takes the assignment in
    `--rebuild cpu=big` for one (kinds have no `=`)."""
    r = getattr(a, "rebuild", None)
    if r and "=" in r:
        a.assign.insert(0, r)
        a.rebuild = "*"
    return a


def _policy(a: argparse.Namespace) -> dict[str, Any]:
    """Engine options from --stale and --rebuild ("*": renew whatever isn't fresh; kinds: rebuild them)."""
    parts = (getattr(a, "rebuild", None) or "").split(",")
    return {"stale": a.stale, "force": [k for k in parts if k and k != "*"], "renew": "*" in parts}


def _source(flow: Flow, a: argparse.Namespace) -> Any:
    """What --workers, --on and --hub make the engine ask before it builds; None without them."""
    workers, on, hub = (getattr(a, k, None) for k in ("workers", "on", "hub"))
    if getattr(a, "detach", False) and not on:
        raise FlowError("--detach leaves a run on another machine, so it needs --on")
    if not (workers or on or hub):
        return None
    from .share.source import Source
    return Source(flow.root, workers, on, hub, detach=getattr(a, "detach", False), jobs=a.jobs, file=a.file)


def _graph(eng: Engine) -> None:
    print(term.table([[(n.kind._xf_kind, "label"), (n.id[:12], "dim"), (_status(n, n.result, True), "status"),
                       (_point(n.point.recipe()), "dim")] for n in eng.graph()], header=["kind", "id", "status", "point"], indent=0))


def _point(recipe: dict[str, Any]) -> str:
    """A point as `key=value ...` (defaults omitted), or "defaults"."""
    return " ".join(f"{k}={_fmt(v)}" for k, v in recipe.items()) or "defaults"


def _summary(eng: Engine) -> list[Node]:
    """Print the build summary to stderr; return the failed or blocked nodes."""
    counts = {s: sum(n.final() == s for n in eng.graph())
              for s in ("built", "fresh", "outdated", "reused", "skipped", "infeasible", "failed", "blocked")}
    err = sys.stderr
    print(term.style("summary:", "label", err) + " " + ", ".join(
        f"{v} {term.style(k, term.TONES[k], err)}" for k, v in counts.items() if v or k == "built"), file=err)
    bad = [n for n in eng.graph() if n.final() in ("failed", "blocked")]
    for n in bad:
        print(f"  {term.style(n.final(), 'bad', err)}: {n.name}: {n.result.reason}", file=err)  # type: ignore[union-attr]
    return bad


def cmd_get(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow get`: build (or with --dry, plan) KIND at every requested point."""
    kind = flow.kind(a.kind)
    points, swept = flow.expand(parse_assignments(flow.schema(), a.assign))
    eng = Engine(flow, **_policy(a), jobs=a.jobs, dry=a.dry, source=_source(flow, a))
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
        print(term.table([[(_fmt(p.recipe()[k]), "label") for k in swept] + [
            (_status(n, r, a.dry), "status"),
            (_rel(r.out), "value") if isinstance(r, Artifact) else (r.reason, "dim")] for p, n, r in rows],
            header=[*swept, "status", "path"], indent=0))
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
    eng = Engine(flow, **_policy(a), jobs=a.jobs, dry=a.dry, source=_source(flow, a))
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


def _tree(n: Node, depth: int, out: list[list[Any]]) -> list[list[Any]]:
    """Rows for n's dependency tree: kind (indented by depth), id, status."""
    for d in n.deps:
        out.append([("  " * depth + d.kind._xf_kind, "label"), (d.id[:12], "dim"), (_status(d, d.result, True), "status")])
        _tree(d, depth + 1, out)
    return out


SHOW_PARTS = ("point", "rule", "id", "fp", "status", "path", "reason", "reads", "files", "fields", "deps")
FILES_SHOWN = 12   # input files listed before `show` just counts them


def _show_info(p: Any, n: Node | None, r: Any) -> dict[str, Any]:
    """Everything `show` knows about one point, by part."""
    info: dict[str, Any] = {"point": p.recipe()}
    if n is None:
        return {**info, "status": r.status, "reason": r.reason}
    info.update(rule=n.rule.name, id=n.id, fp=n.fp, status=_status(n, r, True), reads=dict(n.reads),
                files={f: h for f, h in n.file_hashes.items()},
                deps=[{"kind": d.kind._xf_kind, "id": d.id, "status": _status(d, d.result, True)} for d in n.deps])
    if isinstance(r, Artifact):
        info.update(path=r.out, fields=fields(r))
        if missing_fields(r):   # an older build, made before these fields existed
            info["absent"] = missing_fields(r)
    elif isinstance(r, Outcome):
        info["reason"] = r.reason
    return info


def _part(info: dict[str, Any], part: str) -> Any:
    """`part` of a show: a section (reads, files, ...) or one value of one (reads.KEY, fields.NAME)."""
    section, _, key = part.partition(".")
    if section not in SHOW_PARTS:
        raise FlowError(f"no part {part!r}; parts: {', '.join(SHOW_PARTS)}, reads.KEY, fields.NAME{suggest(section, SHOW_PARTS)}")
    if section not in info:
        raise FlowError(f"{part!r}: this artifact has no {section} (status {info.get('status')})")
    v = info[section]
    if not key:
        return v
    if not isinstance(v, dict) or key not in v:
        have = list(v) if isinstance(v, dict) else []
        raise FlowError(f"no {section} {key!r}; {section}: {', '.join(have) or 'none'}{suggest(key, have)}")
    return v[key]


EXPLORER_MAX = 5   # windows `show --explorer` opens at once


def open_folder(path: Path) -> None:
    """Open `path` in the system's file manager (Finder, or the desktop's default via
    xdg-open), without waiting for it. Raises FlowError when there is no way to."""
    if sys.platform == "darwin":
        cmd = ["open", str(path)]
    else:
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or "microsoft" in os.uname().release.lower()):
            raise FlowError("no graphical session to open a file explorer in (no DISPLAY or WAYLAND_DISPLAY)")
        opener = next((c for c in (["xdg-open"], ["gio", "open"], ["wslview"]) if shutil.which(c[0])), None)
        if opener is None:
            raise FlowError("no program to open folders with: install xdg-utils (xdg-open)")
        cmd = [*opener, str(path)]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def _explore(flow: Flow, kind: Any, rows: list) -> int:
    """`show --explorer`: open each point's store folder in the file explorer. The fresh entry if
    there is one, else the latest built (a stale artifact's); unbuilt ones are an error."""
    store, found, errors = Store(flow.root), [], []
    for p, n, r in rows:
        what = f"{kind._xf_kind} {_point(p.recipe())}"
        if n is None:
            errors.append(f"{what}: {r.status}: {r.reason}")
            continue
        fp = n.fp if n.fp in store.complete(n.id) else store.latest(n.id)
        if fp is None:
            errors.append(f"{what}: not built yet; build it with: " + f"xflow get {kind._xf_kind} {assignments(p.recipe())}".rstrip())
        else:
            found.append((what, store.dir / n.id / fp, fp == n.fp))
    if len(found) > EXPLORER_MAX:
        raise FlowError(f"{len(found)} artifacts at these points; --explorer opens at most {EXPLORER_MAX}: narrow the point")
    for what, path, fresh in found:
        try:
            open_folder(path)
            print(f"opened {term.style(_rel(path), 'value')}  {term.style(what if fresh else what + ' (stale: its latest build)', 'dim')}")
        except FlowError as e:
            errors.append(f"{e}; the folder is {_rel(path)}")
    for e in errors:
        print(f"error: {e}", file=sys.stderr)
    return 1 if errors else 0


def cmd_show(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow show`: id, fp, status, reads, input files, fields and dep tree, without building.
    Long values are shortened unless -v; --part prints one part (or one value) in full;
    --explorer opens the artifact's store folder in the system's file explorer."""
    kind = flow.kind(a.kind)
    points, _ = flow.expand(parse_assignments(flow.schema(), a.assign))
    with _results_only_on_stdout():
        rows = Engine(flow, dry=True).run(kind, points)
    if getattr(a, "explorer", False):
        if getattr(a, "part", None) or getattr(a, "json", False):
            raise FlowError("--explorer opens a folder; leave out --part and --json")
        return _explore(flow, kind, rows)
    infos = [_show_info(p, n, r) for p, n, r in rows]
    parts = getattr(a, "part", None) or []
    if getattr(a, "json", False):
        data = [{q: _part(i, q) for q in parts} if parts else i for i in infos]
        print(json.dumps(data if len(data) != 1 else data[0], indent=1, default=str))
        return 0
    for idx, ((p, n, r), info) in enumerate(zip(rows, infos)):
        title = f"{term.head(kind._xf_kind)}  {term.style(_point(info['point']), 'value')}"
        if parts:
            for q in parts:
                v = _part(info, q)
                if len(infos) > 1 or len(parts) > 1:
                    print(term.style(f"# {kind._xf_kind} {_point(info['point'])}: {q}", "dim"))
                if q == "files":
                    print(term.table([[(h, "dim"), (f, "label")] for f, h in v.items()], indent=0))
                elif q == "deps":
                    print(term.table(_tree(n, 0, []), indent=0)) if n else None
                elif q == "status":
                    print(term.status(v))
                else:
                    print(term.items(v, _rel))
            continue
        print(("\n" if idx else "") + title)
        short: list[str] = []

        def val(v: Any, where: str) -> str:
            if a.verbose:
                return term.fmt(v, _rel)
            text, cut = term.brief(v, _rel)
            if cut:
                short.append(where)
            return text
        top = [[("status", "label"), (info["status"], "status")]]
        for k in ("rule", "id", "fp", "path", "reason"):
            if info.get(k) is not None:
                top.append([(k, "label"), (_rel(info[k]) if k == "path" else str(info[k]),
                                           "dim" if k in ("id", "fp") else "value")])
        print(term.table(top))
        if n is None:
            continue
        print(term.head("  reads") + ("" if info["reads"] else term.style("  none", "dim")))
        if info["reads"]:
            print(term.table([[(k, "label"), (val(v, f"reads.{k}"), "value")] for k, v in info["reads"].items()], indent=4))
        files = info["files"]
        print(term.head("  files") + term.style(f"  {len(files)}" if files else "  none", "dim"))
        if files and (a.verbose or len(files) <= FILES_SHOWN):
            print(term.table([[(h, "dim"), (f, "label")] for f, h in files.items()], indent=4))
        elif files:
            short.append("files")
        if "fields" in info:
            print(term.head("  fields"))
            print(term.table([[(k, "label"), (val(v, f"fields.{k}"), "value")] for k, v in info["fields"].items()] +
                             [[(k, "label"), ("not in this build (made by older rule code; --rebuild renews it)", "dim")]
                              for k in info.get("absent", [])], indent=4))
        print(term.head("  deps") + ("" if n.deps else term.style("  none", "dim")))
        if n.deps:
            print(term.table(_tree(n, 0, []), indent=4))
        if short:
            cmd = f"xflow show {kind._xf_kind} {assignments(info['point'])}".rstrip()
            print(term.style(f"  shortened: {', '.join(short)}. One in full: {cmd} --part {short[0]}; all: -v", "dim"))
    return 0


STORED_STATUSES = ("fresh", "outdated", "stale", "orphan", "n/a", "infeasible", "pending", "blocked", "failed")


def _ls_stored(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow ls --stored [KIND ...]`: every stored artifact (its latest entry) by kind, with its
    point and whether it is fresh or stale, planned dry (nothing is built). An entry the flow no
    longer produces at its point (its kind, keys or rule changed) is an orphan."""
    want = {x.strip() for x in (a.status or "").split(",") if x.strip()}
    if want - set(STORED_STATUSES):
        bad = sorted(want - set(STORED_STATUSES))[0]
        raise FlowError(f"no status {bad!r}; statuses: {', '.join(STORED_STATUSES)}{suggest(bad, STORED_STATUSES)}")
    metas = Store(flow.root).entries()
    known = list(flow.kinds) + sorted({m.get("kind") for m in metas.values()} - set(flow.kinds) - {None})
    for k in a.kinds:   # the flow's kinds, and those only the store still has (orphans)
        if k not in known:
            raise FlowError(f"unknown kind {k!r}; kinds: {', '.join(known)}{suggest(k, known)}")
    metas = {i: m for i, m in metas.items() if not a.kinds or m.get("kind") in a.kinds}
    rows: dict[str, tuple[str, str]] = {}   # id -> (status, reason)
    todo: dict[Any, list[tuple[str, Any]]] = {}
    for i, m in metas.items():
        try:
            p = flow.schema().point(m["point"])
            flow.schema().flatten(p)
            todo.setdefault(flow.kind(m["kind"]), []).append((i, p))
        except Exception as e:   # its kind or keys are gone
            rows[i] = ("orphan", f"{type(e).__name__}: {e}" if not isinstance(e, FlowError) else str(e))
    eng = Engine(flow, dry=True)
    with _results_only_on_stdout():
        for kind, items in todo.items():
            for (i, _), (_, n, r) in zip(items, eng.run(kind, [p for _, p in items])):
                if n is not None and n.id == i:
                    rows[i] = (n.status or "stale", "")
                elif n is None:
                    rows[i] = (r.status, r.reason)
                else:
                    rows[i] = ("orphan", f"the flow now makes {n.id[:12]} at this point")
    shown = {i: m for i, m in metas.items() if not want or rows[i][0] in want}
    if a.json:
        print(json.dumps([{"kind": m["kind"], "id": i, "point": m["point"], "status": rows[i][0], "reason": rows[i][1],
                           "built": m.get("start"), "entry": str(Store(flow.root).dir / i / m["fp"])}
                          for i, m in shown.items()], indent=1, default=str))
        return 0
    if not shown:
        print(term.style("nothing stored" + (" matches" if metas else ""), "dim"))
        return 0
    order = [k for k in flow.kinds if any(m["kind"] == k for m in shown.values())]
    order += sorted({m["kind"] for m in shown.values()} - set(order))   # kinds the flow no longer has
    counts = lambda ids: ", ".join(f"{sum(rows[i][0] == s for i in ids)} {s}" for s in STORED_STATUSES
                                   if any(rows[i][0] == s for i in ids))
    for n_, k in enumerate(order):
        ids = [i for i, m in shown.items() if m["kind"] == k]
        keys = sorted({key for i in ids for key in shown[i]["point"]})
        num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
        ids.sort(key=lambda i: [(0, v, "") if num(v) else (1, 0, _fmt(v)) if key in shown[i]["point"] else (2, 0, "")
                                for key in keys for v in [shown[i]["point"].get(key)]] + [(3, 0, i)])   # numbers as numbers
        table = [[(_fmt(shown[i]["point"][key]), "label") if key in shown[i]["point"] else ("–", "dim") for key in keys] +
                 [(rows[i][0], "status"),
                  (time.strftime("%Y-%m-%d %H:%M", time.localtime(shown[i]["start"])), "dim") if shown[i].get("start") else "",
                  (i[:12], "dim"), (rows[i][1], "dim")] for i in ids]
        print(("\n" if n_ else "") + term.head(k) + term.style(f"  {len(ids)} stored: {counts(ids)}", "dim"))
        print(term.table(table, header=[*keys, "status", "built", "id", "note"]))
    if len(order) > 1:
        print("\n" + term.style("all", "label") + term.style(f"  {len(shown)} stored: {counts(list(shown))}", "dim"))
    return 0


def cmd_ls(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow ls`: groups, params, kinds, rules and actions by module, resources (--json: all).
    Long values (a domain, a variant's list) are shortened unless -v. --stored lists the store."""
    if getattr(a, "stored", False):
        return _ls_stored(flow, a)
    if getattr(a, "kinds", None) or getattr(a, "status", None):
        raise FlowError("kinds and --status list stored artifacts: add --stored")
    d = flow.describe()
    if a.json:
        print(json.dumps(d, indent=1))
        return 0
    val = (lambda v: term.fmt(v)) if getattr(a, "verbose", False) else (lambda v: term.brief(v)[0])
    first = lambda doc: (doc or "").strip().splitlines()[0] if (doc or "").strip() else ""
    print(term.head("groups"))
    for k, g in d["groups"].items():
        cols = [f for f in g["fields"] if any(f in v["values"] for v in g["variants"].values())]
        mark = lambda name: ("default", "dim") if name == g["default"] else ""
        if not cols:   # variants alone: a line
            names = [term.style(n, "value") + (term.style(" (default)", "dim") if n == g["default"] else "") for n in g["variants"]]
            print(f"  {term.style(k, 'sub')}  " + ", ".join(names))
            continue
        print(f"  {term.style(k, 'sub')}")
        print(term.table([[(name, "label"), mark(name)] + [(val(v["values"][f]), "value") if f in v["values"] else ("–", "dim")
                                                         for f in cols] for name, v in g["variants"].items()],
                         header=["variant", "", *cols], indent=4))
    print(term.head("params"))
    print(term.table([[(f"{ns}.{f}", "label"), (x["type"], "dim"), (val(x["default"]), "value"),
                       (val(x["domain"]), "dim") if "domain" in x else ""]
                      for ns, p in d["params"].items() for f, x in p["fields"].items()],
                     header=["param", "type", "default", "domain"]))
    if d["derived"]:
        print(term.head("derived") + "  " + ", ".join(term.style(k, "label") for k in d["derived"]))
    print(term.head("kinds"))
    print(term.table([[(name, "label") if i == 0 else "", (f, "value"), (t, "dim")]
                      for name, k in d["kinds"].items() for i, (f, t) in enumerate(k["fields"].items() or [("", "")])],
                     header=["kind", "field", "type"]))
    res = lambda r: ", ".join(f"{k}={v}" for k, v in r.get("resources", {}).items())
    for title in ("rules", "actions"):
        modules: dict[str, list] = {}
        for r in d[title]:
            modules.setdefault(r["module"], []).append(r)
        if not modules:
            continue
        print(term.head(title))
        rows: list[Any] = []
        for m, rs in modules.items():   # one table, so columns line up across modules
            if m:
                rows.append(m)
            rows += [[(r["name"], "label"), (r["kind"], "value"), (", ".join(r["when"]), "dim"),
                      ("sticky", "value") if r["sticky"] else "", (res(r), "dim"), (first(r["doc"]), "dim")]
                     if title == "rules" else
                     [(r["name"], "label"), (", ".join(r["when"]), "dim"), (res(r), "dim"), (first(r["doc"]), "dim")]
                     for r in rs]
        print(term.table(rows, header=["rule", "makes", "when", "", "resources", "about"] if title == "rules"
                         else ["action", "when", "resources", "about"], indent=4))
    print(term.head("resources") + "  " + "  ".join(f"{term.style(k, 'label')}={term.style(str(v), 'value')}"
                                                    for k, v in d["resources"].items()))
    return 0


def cmd_check(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow check [KIND ...]`: absolute paths left in stored results (each artifact's latest
    build): in their fields, and in the files of theirs the fields point to."""
    from .share.check import Checker
    store, checker = Store(flow.root), Checker(Path(flow.root), Store(flow.root).base)
    metas = store.entries()
    kinds = [flow.kind(k)._xf_kind for k in a.kinds] or list(flow.kinds)
    out, checked, packed = [], 0, 0
    for i, m in sorted(metas.items(), key=lambda x: (kinds.index(x[1]["kind"]) if x[1]["kind"] in kinds else -1, x[0])):
        r = store.load(flow.kind(m["kind"]), i, m["fp"]) if m["kind"] in kinds else None
        if isinstance(r, Artifact):
            found, unsearched = checker.artifact(r)
            checked, packed = checked + 1, packed + len(unsearched)
            if found or unsearched:
                out.append({"kind": m["kind"], "point": m["point"], "id": i, "path": str(r.out),
                            "found": [f._asdict() for f in found], "unsearched": unsearched})
    bad = [r for r in out if r["found"]]
    if a.json:
        print(json.dumps(out, indent=1))
        return 1 if bad else 0
    for r in bad:
        print(f"{term.head(r['kind'])}  {term.style(_point(r['point']), 'value')}  {term.style(_rel(r['path']), 'dim')}")
        print(term.table([[(f["where"], "label"), (f"{f['count']}×", "dim"), (f["path"], "value")] for f in r["found"]], indent=2))
    n = lambda k, what: f"{k} {what}{'' if k == 1 else 's'}"
    print(("\n" if bad else "") + term.style(f"{n(checked, 'result')} checked: ", "label")
          + (f"{len(bad)} with absolute paths" if bad else "no absolute paths")
          + (f"; {n(packed, 'compressed file')} not searched (--json lists them)" if packed else ""))
    return 1 if bad else 0


def cmd_gc(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow gc`: mark-and-sweep the store from all `latest` entries (with --on: on those machines; with
    --hub: what nobody uses there)."""
    if a.on or a.hub or a.days is not None:
        from .share.manage import gc
        return gc(flow, a)
    kept, removed = Store(flow.root).gc()
    print(f"gc: kept {kept} entries, removed {removed}")
    return 0


def cmd_runs(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow runs`: what machines are building for others, started with --on."""
    from .share.manage import runs
    return runs(flow, a)


def cmd_web(flow: Flow, a: argparse.Namespace) -> int:
    """`xflow web`: serve the optional web UI (pycrossflow.web)."""
    from .web import serve
    serve(flow, a.host, a.port, a.open)
    return 0


def parser() -> argparse.ArgumentParser:
    """The `xflow` argument parser (also used by the web UI's command line)."""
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
        g.add_argument("--rebuild", nargs="?", const="*", metavar="K1,K2",
                       help="renew what isn't fresh (outdated, and stale ones, sticky too); "
                            "with kinds: rebuild those, even when fresh")
        g.add_argument("-j", dest="jobs", type=int, help="cpu capacity")
        g.add_argument("--workers", metavar="M1,M2",
                       help="fetch heavy results from these machines rather than build them "
                            "(HOST for the same place below the home directory, or HOST:PATH)")
        g.add_argument("--on", metavar="M1,M2",
                       help="build what is missing on this machine, and fetch it; of several, on the first that is free "
                            "(`.`: on this one, in the background)")
        g.add_argument("--hub", metavar="HOST:PATH",
                       help="a folder shared with others: fetch heavy results from there, put those there that this command "
                            "uses, and don't build what somebody else is building")
        g.add_argument("--detach", action="store_true", help="with --on: don't wait for it; the same command fetches it later")
    sh = sub.choices["show"]
    sh.add_argument("-v", "--verbose", action="store_true", help="show long values and every input file in full")
    sh.add_argument("--part", action="append", metavar="PART",
                    help="print one part in full: reads, files, fields, deps, ..., or reads.KEY, fields.NAME (repeatable)")
    sh.add_argument("--json", action="store_true", help="print it (or the parts) as JSON")
    sh.add_argument("--explorer", action="store_true",
                    help="open the artifact's store folder in the system's file explorer (fresh entry, else latest)")
    g = sub.choices["get"]
    g.add_argument("--link", metavar="DIR", help="symlink results to DIR/<k=v,...>")
    g.add_argument("--json", action="store_true", help="print results as JSON")
    ls = sub.add_parser("ls", parents=[common(argparse.SUPPRESS)], help="list the project's declarations")
    ls.add_argument("kinds", nargs="*", metavar="KIND", help="with --stored: only these kinds")
    ls.add_argument("--stored", action="store_true",
                    help="list stored artifacts by kind: point, fresh or stale, when built (planned, nothing built)")
    ls.add_argument("--status", metavar="S1,S2", help="with --stored: only these statuses (fresh, stale, orphan, ...)")
    ls.add_argument("--json", action="store_true", help="everything, as JSON")
    ls.add_argument("-v", "--verbose", action="store_true", help="show long values (domains, lists) in full")
    ck = sub.add_parser("check", parents=[common(argparse.SUPPRESS)],
                        help="find absolute paths in stored results, which tie them to this machine")
    ck.add_argument("kinds", nargs="*", metavar="KIND", help="only these kinds")
    ck.add_argument("--json", action="store_true", help="findings and unsearched files, as JSON")
    gc = sub.add_parser("gc", parents=[common(argparse.SUPPRESS)], help="remove unreachable store entries")
    gc.add_argument("--on", metavar="M1,M2", help="on these machines")
    gc.add_argument("--hub", metavar="HOST:PATH", help="on this hub, what nobody has used for --days")
    gc.add_argument("--days", type=float, metavar="N")
    ru = sub.add_parser("runs", parents=[common(argparse.SUPPRESS)], help="what was started with --on, and what is in use there")
    ru.add_argument("machines", nargs="?", metavar="M1,M2", help="default: this one")
    ru.add_argument("--stop", metavar="RUN", help="end a run")
    ru.add_argument("--log", metavar="RUN", help="print what a run says, until it ends")
    ru.add_argument("--json", action="store_true", help="everything, as JSON")
    w = sub.add_parser("web", parents=[common(argparse.SUPPRESS)], help="serve the web UI")
    w.add_argument("--host", default="127.0.0.1", help="address to listen on (default: localhost only)")
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--open", action="store_true", help="open it in a browser")
    return ap


def main(argv: list[str] | None = None) -> int:
    """Entry point of the `xflow` command."""
    a = rebuild_option(parser().parse_args(argv))
    global _CWD
    _CWD = os.getcwd()
    if getattr(a, "link", None):
        a.link = os.path.abspath(a.link)
    try:
        a.file = a.file and os.path.abspath(a.file)
        for name in ("workers", "on", "hub", "machines"):   # loading the project changes the directory
            if getattr(a, name, None):
                setattr(a, name, ",".join(os.path.abspath(m) if m.startswith(("./", "../")) else m
                                          for m in getattr(a, name).split(",")))
        flow = load(a.file)
        return {"get": cmd_get, "show": cmd_show, "do": cmd_do, "ls": cmd_ls, "check": cmd_check, "gc": cmd_gc,
                "runs": cmd_runs, "web": cmd_web}[a.cmd](flow, a)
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
