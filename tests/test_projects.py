"""v0.3 M2: API fixes (plan rows, optional globs, CommandFailed, uses=) and multi-module
projects (rule names, package projects, reloading)."""
import os
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

import pycrossflow
from pycrossflow import Artifact, Axis, CommandFailed, Flow, FlowError, Params, sh
from pycrossflow.config import H
from pycrossflow.engine import Engine
from conftest import make_project


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


def ids(flow, kind):
    return {n.kind._xf_kind: (n.id, n.fp) for n in flow.plan(kind)}


# ---- D: API fixes ----------------------------------------------------------------------------

def test_plan_rows_carry_reasons(proj):
    flow, ns = proj
    plan = flow.plan(ns.ClosedBitstream, {"target": ["arty_a7", "sky130"]})
    assert isinstance(plan, list) and all(hasattr(n, "status") for n in plan)   # as in v0.2
    (p1, n1, r1), (p2, n2, r2) = plan.rows
    assert r1.status == "pending" and "dynamic dependency" in r1.reason
    assert n2 is None and r2.status == "n/a" and "when=Fpga" in r2.reason


def test_files_optional_and_normalized(tmp_path, capsys):
    flow = Flow()
    flow.root = tmp_path / "proj"
    flow.root.mkdir()
    write(tmp_path / "shared/a.c", "x")

    class F(Artifact):
        files: list[Path]

    @flow.rule(F)
    def f(c):
        got = c.files("../shared/*.c") + c.files("*.S", optional=True)
        return lambda out: F(files=got)

    (n,) = flow.plan(F)
    assert n.paths == [tmp_path / "shared/a.c"]           # no "proj/../" in the path
    assert "matches nothing" not in capsys.readouterr().err
    assert list(n.file_hashes) == ["../shared/a.c"]


def test_files_are_globbed_once_per_invocation_in_path_order(tmp_path):
    flow = Flow()
    flow.root = tmp_path
    for f in ("src/a/b.c", "src/a.b.c", "src/a-z.c", "src/a/x/y.c", "lib/z.c"):   # "a/b" < "a.b" as paths
        write(tmp_path / f, f)

    @flow.config
    class P(Params):
        n: int = Axis(0, [0, 1, 2])

    class F(Artifact):
        files: list[Path]

    @flow.rule(F)
    def f(c):
        n = c[P].n
        got = c.files("src/**/*.c") if n < 2 else c.files("lib/*.c", "src/**/*.c")
        return lambda out: F(files=got)

    import glob as g
    calls = []
    real = g.glob
    g.glob = lambda *a, **k: (calls.append(a[0]), real(*a, **k))[1]
    try:
        eng = Engine(flow, dry=True)
        rows = eng.run(F, flow.expand({"p.n": "*"})[0])
    finally:
        g.glob = real
    n0, n1, n2 = (n for _, n, _ in rows)
    expected = sorted(Path(p) for p in real(str(tmp_path / "src/**/*.c"), recursive=True))
    assert n0.paths == n1.paths == expected and expected[0].name == "b.c"
    assert n2.paths == sorted(expected + [tmp_path / "lib/z.c"])
    assert len(calls) == 2                                 # src/** once for all three, lib/* once
    for n in (n0, n2):                                     # fps as defined in SPEC 5.2
        assert n.fp == H(n.id, n.rule.code, n.file_hashes, {d.id: d.chosen_fp for d in n.deps})
    assert n0.file_hashes is n1.file_hashes                # one file set, hashed once


def test_command_failed_carries_returncode_and_output():
    with pytest.raises(CommandFailed) as e:
        sh(["sh", "-c", "echo finding 1; echo finding 2; exit 4"], capture=True)
    assert e.value.returncode == 4 and e.value.output == "finding 1\nfinding 2\n"
    with pytest.raises(CommandFailed) as e:
        sh(["false"])
    assert e.value.returncode == 1 and e.value.output is None


def test_uses_adds_helper_code_to_fp_only(tmp_path):
    write(tmp_path / "helpers.py", """
        def report(x):
            return x + 1
    """)
    write(tmp_path / "crossflow.py", """
        import helpers
        from pycrossflow import Flow, Artifact

        flow = Flow()

        class A(Artifact):
            x: int

        class B(Artifact):
            x: int

        class C(Artifact):
            x: int

        @flow.rule(A, uses=[helpers.report])
        def a(c):
            return lambda out: A(x=helpers.report(1))

        @flow.rule(B)
        def b(c):
            dep = c.need(A)
            return lambda out: B(x=dep.x)

        @flow.rule(C, uses=[helpers])
        def cc(c):
            return lambda out: C(x=0)
    """)
    flow = pycrossflow.load(tmp_path / "crossflow.py")
    before = {k: ids(flow, k) for k in ("b", "c")}
    write(tmp_path / "helpers.py", """
        def report(x):
            return x + 2   # changed
    """)
    flow = pycrossflow.load(tmp_path / "crossflow.py")
    after = {k: ids(flow, k) for k in ("b", "c")}
    for k, kinds in (("b", ("a", "b")), ("c", ("c",))):
        for kind in kinds:
            (i0, f0), (i1, f1) = before[k][kind], after[k][kind]
            assert i0 == i1 and f0 != f1, kind                    # id kept, fp changed
    with pytest.raises(FlowError, match="cannot read the source of 3"):
        flow.rule(flow.kinds["a"], uses=[3], name="x")(lambda c: None)


# ---- F: multi-module projects ------------------------------------------------------------------

INDEX = """
    from pycrossflow import Flow, Params, Artifact

    flow = Flow()

    @flow.config
    class P(Params):
        n: int = 1

    class A(Artifact):
        x: int

    class B(Artifact):
        x: int
"""

RULE_A = """
    from crossflow import A, flow

    @flow.rule(A)
    def make_a(c):
        n = c["p.n"]
        return lambda out: A(x=n)
"""

RULE_B = """
    import os
    from crossflow import A, B, flow

    VERSION = os.environ.get("XF_RULE_B_VERSION", "1")

    @flow.rule(B, version=VERSION)
    def make_b(c):
        a = c.need(A)
        return lambda out: B(x=a.x)
"""


def package(tmp_path, **modules):
    write(tmp_path / "crossflow/__init__.py", INDEX)
    for name, text in modules.items():
        write(tmp_path / f"crossflow/{name}.py", text)
    return tmp_path / "crossflow"


def test_project_root_is_known_while_it_imports(tmp_path):
    pkg = package(tmp_path / "pkg", a=RULE_A + "\n    ROOT_IN_A = flow.root\n")
    write(pkg / "__init__.py", INDEX + "    ROOT_AT_IMPORT = flow.root\n")
    pycrossflow.load(pkg)
    m = sys.modules["crossflow"]
    assert m.ROOT_AT_IMPORT == sys.modules["crossflow.a"].ROOT_IN_A == tmp_path / "pkg"   # not crossflow/
    write(tmp_path / "file/crossflow.py", INDEX + "    ROOT_AT_IMPORT = flow.root\n")
    pycrossflow.load(tmp_path / "file/crossflow.py")
    assert sys.modules["crossflow"].ROOT_AT_IMPORT == tmp_path / "file"


def test_file_declares_exactly_one(tmp_path):
    flow = Flow()
    flow.root = tmp_path
    for f in ("xdc/a.xdc", "xdc/b.xdc"):
        write(tmp_path / f, f)

    @flow.config
    class Board(Params):
        xdc: str = "xdc/a.xdc"

    class F(Artifact):
        xdc: Path

    @flow.rule(F)
    def f(c):
        x = c.file(c[Board].xdc)
        return lambda out: F(xdc=x)

    assert flow.get(F).xdc == tmp_path / "xdc/a.xdc"
    (n,) = flow.plan(F)
    assert n.paths == [tmp_path / "xdc/a.xdc"] and n.globs == ["xdc/a.xdc"] and n.status == "fresh"
    write(tmp_path / "xdc/a.xdc", "edited")
    assert flow.plan(F)[0].status == "stale"                              # declared: hashed
    with pytest.raises(FlowError, match=r"c\.file\('xdc/\*\.xdc'\): expected one file, found 2: a\.xdc, b\.xdc"):
        flow.get(F, {"board.xdc": "xdc/*.xdc"})
    with pytest.raises(FlowError, match=r"c\.file\('xdc/c\.xdc'\): expected one file, found none"):
        flow.get(F, {"board.xdc": "xdc/c.xdc"})


def test_rule_names_are_function_names(proj):
    flow, ns = proj
    assert {r.name for r in flow.rules} >= {"make_project.<locals>.filelist",
                                            "make_project.<locals>.implement"}
    f = Flow()

    class A(Artifact):
        x: int

    f.rule(A, name="first")(lambda c: None)
    with pytest.raises(FlowError, match=r"duplicate rule name '.*<lambda>' \(rules are named after their function; pass name="):
        f.rule(A)(lambda c: None)
        f.rule(A)(lambda c: None)


def test_package_project_imports_all_submodules(tmp_path, monkeypatch):
    package(tmp_path, a=RULE_A, b=RULE_B)            # nobody imports crossflow.a or .b
    (tmp_path / "sub/dir").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "sub/dir")
    flow = pycrossflow.load()                        # found by walking up
    assert flow.root == tmp_path and os.getcwd() == str(tmp_path)
    assert {r.name: r.fn.__module__ for r in flow.rules} == {"make_a": "crossflow.a",
                                                             "make_b": "crossflow.b"}
    assert flow.plan("b").rows[0][1] is not None


def test_moving_a_rule_between_modules_keeps_ids(tmp_path):
    pkg = package(tmp_path, a=RULE_A, b=RULE_B)
    before = ids(pycrossflow.load(pkg), "b")
    (pkg / "a.py").unlink()                          # make_a moves into b.py
    write(pkg / "b.py", textwrap.dedent(RULE_B) + textwrap.dedent(RULE_A).replace("from crossflow import A, flow", ""))
    after = ids(pycrossflow.load(pkg), "b")
    assert before == after


def test_reload_reimports_project_modules(tmp_path, monkeypatch):
    pkg = package(tmp_path, a=RULE_A, b=RULE_B)
    monkeypatch.setenv("XF_RULE_B_VERSION", "1")
    v1 = ids(pycrossflow.load(pkg), "b")["b"][0]
    monkeypatch.setenv("XF_RULE_B_VERSION", "2")
    flow = pycrossflow.load(pkg)                     # crossflow.b runs again, on the new flow
    assert [r.version for r in flow.rules if r.name == "make_b"] == ["2"]
    assert ids(flow, "b")["b"][0] != v1


def test_reload_reimports_helpers_outside_the_project(tmp_path, monkeypatch):
    write(tmp_path / "lib/xf_helper_mod.py", "VALUE = 1\n")
    write(tmp_path / "proj/crossflow.py", """
        import sys
        sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent.parent / "lib"))
        import xf_helper_mod
        from pycrossflow import Flow, Artifact
        flow = Flow()

        class A(Artifact):
            x: int

        @flow.rule(A, version=xf_helper_mod.VALUE)
        def a(c):
            return lambda out: A(x=1)
    """)
    assert pycrossflow.load(tmp_path / "proj/crossflow.py").rules[0].version == 1
    write(tmp_path / "lib/xf_helper_mod.py", "VALUE = 2  # edited\n")   # new size: no stale .pyc
    assert pycrossflow.load(tmp_path / "proj/crossflow.py").rules[0].version == 2


def test_single_file_and_package_are_ambiguous_only_by_order(tmp_path, monkeypatch):
    write(tmp_path / "crossflow.py", INDEX)
    package(tmp_path / "inner")
    monkeypatch.chdir(tmp_path / "inner")
    assert pycrossflow.load().root == tmp_path / "inner"   # nearest project wins


def test_example_ids_do_not_depend_on_the_project_path(tmp_path, monkeypatch):
    """Two machines (or checkouts) with the same sources agree on every id and fp (decision 101)."""
    example = Path(__file__).resolve().parents[1] / "examples/cpu_sweep"
    seen = []
    for place in ("a/proj", "b/somewhere/else"):
        d = tmp_path / place
        shutil.copytree(example, d, ignore=shutil.ignore_patterns("build", "results", "__pycache__", ".mypy_cache"))
        monkeypatch.chdir(d)
        flow = pycrossflow.load()
        seen.append({n.name: (n.id, n.fp) for k in flow.kinds for n in flow.plan(k)})
    assert seen[0] == seen[1]
    assert {n.split()[0] for n in seen[0]} >= {"filelist", "elf", "simulator", "cycles", "bitstream"}
