"""M3: store layout, completion marker, (de)serialization, fp, stale policy, locks, gc."""
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import pycrossflow

from pycrossflow import Artifact, Flow, Infeasible, Outcome
from pycrossflow.store import Store
from conftest import make_project


def node_of(flow, kind, spec=None, **opts):
    """The planned node of `kind` (dry run)."""
    return [n for n in flow.plan(kind, spec, **opts) if n.kind is kind][-1]


def edit(path: Path, text: str):
    path.write_text(text)


def test_layout_result_meta_latest(proj, tmp_path):
    flow, ns = proj
    e = flow.get(ns.Elf)
    n = node_of(flow, ns.Elf)
    d = tmp_path / "build/store" / n.id / n.fp
    assert e.out == d and e.elf == d / "prog.elf"
    assert (d.parent / "latest").read_text() == n.fp
    res = json.loads((d / "result.json").read_text())
    assert res == {"kind": "elf", "fields": {"elf": "out:prog.elf"}}
    meta = e.meta
    assert meta["rule"].endswith("compile_bench") and meta["kind"] == "elf"
    assert meta["reads"] == {"sw.isa": "rv32imc", "sw.flags": "-O2", "sw.bench": "coremark"}
    assert meta["globs"] == ["sw/bench/{bench}.c".format(bench="coremark")]
    assert list(meta["files"]) == ["sw/bench/coremark.c"]
    assert meta["id"] == n.id and meta["fp"] == n.fp and meta["point"] == {}
    assert {"code", "version", "deps", "seconds", "host", "pycrossflow"} <= set(meta)
    assert n.status == "fresh" and n.action == "use"


def test_path_serialization_out_root_abs(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    class P(Artifact):
        a: Path
        b: list[Path]
        c: dict[str, Path]
        d: Path | None = None

    @flow.rule(P)
    def p(c):
        return lambda out: P(a=out / "x", b=[tmp_path / "src/y", Path("/etc/hosts")], c={"k": out}, d=None)

    r = flow.get(P)
    data = json.loads((r.out / "result.json").read_text())["fields"]
    assert data == {"a": "out:x", "b": ["root:src/y", "abs:/etc/hosts"], "c": {"k": "out:."}, "d": None}
    again = flow.get(P)
    assert again == r and again.a == r.out / "x" and again.b[1] == Path("/etc/hosts")


def test_dep_handles_resolve_in_run(proj):
    flow, ns = proj
    c = flow.get(ns.Cycles)
    assert c.cycles > 0
    sim = flow.get(ns.Simulator)
    assert sim.command(Path("e")) == ["Vturvo32_top", "icache=4096", "e"]


def test_second_run_does_no_work(proj):
    flow, ns = proj
    flow.sweep(ns.Cycles, {"cpu": ["turvo32", "picorv32"], "sw.bench": "*"})
    before = dict(ns.calls)
    rows = flow.sweep(ns.Cycles, {"cpu": ["turvo32", "picorv32"], "sw.bench": "*"})
    assert dict(ns.calls) == before and all(isinstance(r, ns.Cycles) for _, r in rows)


def test_edit_source_stale_rebuilt_but_sticky_reused(proj, tmp_path, capsys):
    flow, ns = proj
    flow.get(ns.Bitstream)
    assert ns.calls["filelist"] == 1 and ns.calls["bitstream"] == 1
    edit(tmp_path / "rtl/turvo32/core.sv", "module turvo32_top; wire x; endmodule\n")
    fl = node_of(flow, ns.Filelist)
    assert fl.status == "stale" and fl.action == "build"
    b = node_of(flow, ns.Bitstream)
    assert b.status == "stale" and b.action == "reuse"
    flow.get(ns.Bitstream)
    assert ns.calls["filelist"] == 1 and ns.calls["bitstream"] == 1      # reused, so its file list isn't needed
    assert "reusing stale bitstream" in capsys.readouterr().err
    flow.get(ns.Bitstream, stale="rebuild")
    assert ns.calls["filelist"] == 2 and ns.calls["bitstream"] == 2
    flow.get(ns.Bitstream)
    assert ns.calls["bitstream"] == 2 and ns.calls["filelist"] == 2


def test_stale_policies(proj, tmp_path):
    flow, ns = proj
    flow.get(ns.Simulator)
    edit(tmp_path / "rtl/turvo32/core.sv", "changed")
    nodes = {n.kind: n for n in flow.plan(ns.Simulator, stale="reuse")}
    assert nodes[ns.Filelist].action == "reuse"                          # non-sticky reused
    assert nodes[ns.Simulator].action == "use"                           # consistent downstream fp
    flow.get(ns.Simulator, stale="reuse")
    assert ns.calls["filelist"] == 1 and ns.calls["verilate"] == 1
    flow.get(ns.Simulator)                                                # auto: rebuild
    assert ns.calls["filelist"] == 2 and ns.calls["verilate"] == 2


def test_downstream_fp_consistent_under_sticky_reuse(proj, tmp_path):
    flow, ns = proj

    class Report(Artifact):
        wns: float

    @flow.rule(Report)
    def report(c):
        b = c.need(ns.Bitstream)
        return lambda out: Report(wns=b.wns)

    flow.get(Report)
    old = node_of(flow, Report)
    edit(tmp_path / "rtl/turvo32/core.sv", "changed")
    nodes = {n.kind: n for n in flow.plan(Report)}
    bit = nodes[ns.Bitstream]
    assert bit.action == "reuse" and bit.chosen_fp == old.deps[0].chosen_fp != bit.fp
    assert nodes[Report].fp == old.fp and nodes[Report].status == "fresh"
    flow.get(Report)
    assert ns.calls["bitstream"] == 1
    r = flow.get(Report)
    assert r.meta["deps"][0]["fp"] == bit.chosen_fp


@pytest.mark.parametrize("sticky", [False, True])
def test_a_source_edited_during_a_build_makes_it_never_fresh(tmp_path, capsys, sticky):
    flow = Flow()
    flow.root = tmp_path
    (tmp_path / "top.v").write_text("v1")
    (tmp_path / "top.xdc").write_text("x1")
    edits, built = [], []

    class Srcs(Artifact):
        files: list[Path]

    @flow.rule(Srcs)
    def srcs(c):
        files = c.files("*.v")
        return lambda out: Srcs(files=files)

    class Net(Artifact):
        text: str

    @flow.rule(Net, sticky=sticky)
    def net(c):
        xdc, src = c.file("top.xdc"), c.need(Srcs)

        def run(out):                              # like Vivado: reads the files the dep lists
            built.append("net")
            text = src.files[0].read_text() + xdc.read_text()
            if edits:
                src.files[0].write_text(edits.pop())   # the user edits it while it builds
            return Net(text=text)
        return run

    class Report(Artifact):
        text: str

    @flow.rule(Report)
    def report(c):
        n = c.need(Net)

        def run(out):
            built.append("report")
            return Report(text=n.text)
        return run

    edits.append("v2")
    r = flow.get(Report)
    assert "top.v changed while it was built" in capsys.readouterr().err
    store = tmp_path / "build/store"
    net = node_of(flow, Net)                       # top.v is v2 now
    fp = Store(tmp_path).latest(net.id)
    m = json.loads((store / net.id / fp / "meta.json").read_text())
    key = m["changed_key"]
    assert net.status == "stale" and m["inputs_changed"] == ["top.v"] and key != fp == m["fp"]
    assert (store / net.id / fp / "inputs-changed").exists()            # kept in place
    assert r.meta["deps"][0] == {"kind": "net", "id": net.id, "fp": fp, "key": key}
    assert r.meta["inputs_changed"] == ["top.v"]   # its fp covers top.v too (through srcs)
    (tmp_path / "top.v").write_text("v1")          # back to what net's fp was computed from
    n = node_of(flow, Net)
    assert n.fp == fp and n.status == "stale" and n.action == ("reuse" if sticky else "build")
    flow.get(Report)
    assert built == ["net", "report"] + (["report"] if sticky else ["net", "report"])
    assert node_of(flow, Report).status == "fresh"
    if sticky:   # report is built on that build of net: rebuilding net in place renews it too
        flow.get(Report, force=["net"])
        assert built[-2:] == ["net", "report"]
    assert not (store / net.id / fp / "inputs-changed").exists()        # rebuilt clean, in place
    assert node_of(flow, Net).status == "fresh"


def test_force_rebuilds_fresh(proj):
    flow, ns = proj
    flow.get(ns.Simulator)
    assert node_of(flow, ns.Filelist, force=["filelist"]).action == "build"
    flow.get(ns.Simulator, force=["filelist"])
    assert ns.calls["filelist"] == 2 and ns.calls["verilate"] == 1     # same fp downstream
    flow.get(ns.Bitstream)
    flow.get(ns.Bitstream, force=[ns.Bitstream])                        # sticky + force
    assert ns.calls["bitstream"] == 2


def test_infeasible_cached_not_rerun(proj):
    flow, ns = proj
    rows = flow.sweep(ns.ClosedBitstream, {"impl.max_seeds": 2})
    (_, r), = rows
    assert isinstance(r, Outcome) and r.status == "infeasible" and r.reason == "no seed met timing"
    assert ns.calls["closure_fail"] == 1 and ns.calls["bitstream"] == 2
    n = node_of(flow, ns.ClosedBitstream, {"impl.max_seeds": 2})
    res = json.loads((Store(flow.root).dir / n.id / n.fp / "result.json").read_text())
    assert res == {"__infeasible__": "no seed met timing"}
    (_, r2), = flow.sweep(ns.ClosedBitstream, {"impl.max_seeds": 2})
    assert r2.status == "infeasible" and ns.calls["closure_fail"] == 1
    with pytest.raises(Infeasible, match="no seed met timing"):
        flow.get(ns.ClosedBitstream, {"impl.max_seeds": 2})


def test_infeasible_propagates_to_dependents(proj):
    flow, ns = proj

    class Uses(Artifact):
        x: int

    @flow.rule(Uses)
    def uses(c):
        b = c.need(ns.ClosedBitstream)
        return lambda out: Uses(x=b.seed)

    (_, r), = flow.sweep(Uses, {"impl.max_seeds": 1})
    assert r.status == "infeasible" and r.reason == "closed_bitstream infeasible: no seed met timing"


def test_crash_debris_removed_before_rebuild(proj):
    flow, ns = proj
    n = node_of(flow, ns.Elf)
    d = Store(flow.root).dir / n.id / n.fp
    d.mkdir(parents=True)
    (d / "junk.o").write_text("half-written")
    assert n.status == "missing"
    e = flow.get(ns.Elf)
    assert not (d / "junk.o").exists() and (d / "result.json").exists() and e.out == d


def test_stored_result_of_another_kind_is_missing_and_odd_fields_are_absent(proj):
    flow, ns = proj
    e = flow.get(ns.Elf)
    rj = e.out / "result.json"
    rj.write_text(json.dumps({"kind": "netlist", "fields": {"elf": "out:prog.elf"}}))
    n = node_of(flow, ns.Elf)
    assert n.status == "missing" and n.action == "build"                    # another kind's result
    flow.get(ns.Elf)
    assert ns.calls["elf"] == 2
    rj.write_text(json.dumps({"kind": "elf", "fields": {"elf": "out:prog.elf", "size": 3}}))
    assert flow.get(ns.Elf).elf.name == "prog.elf" and ns.calls["elf"] == 2  # a removed field: ignored
    rj.write_text(json.dumps({"kind": "elf", "fields": {"elf": 42}}))
    with pytest.raises(pycrossflow.MissingField, match="has no field 'elf'"):  # no longer its type: absent
        flow.get(ns.Elf).elf


def test_failed_build_moved_to_failed(proj, tmp_path):
    flow, ns = proj

    class Boom(Artifact):
        x: int

    @flow.rule(Boom)
    def boom(c):
        def run(out):
            (out / "partial").write_text("x")
            raise RuntimeError("tool crashed")
        return run

    (_, r), = flow.sweep(Boom)
    assert r.status == "failed" and "tool crashed" in r.reason
    failed = list((tmp_path / "build/failed").iterdir())
    assert len(failed) == 1 and failed[0].name.startswith("boom-")
    assert (failed[0] / "partial").exists() and "RuntimeError" in (failed[0] / "crossflow.log").read_text()
    n = node_of(flow, Boom)
    assert not (Store(flow.root).dir / n.id / n.fp).exists()


PROJECT = '''
import os, time
from pathlib import Path
from pycrossflow import Flow, Artifact

flow = Flow()

class Slow(Artifact):
    n: int

@flow.rule(Slow)
def slow(c):
    def run(out):
        with open(Path(__file__).parent / "calls.txt", "a") as f:
            f.write(f"{os.getpid()}\\n")
        time.sleep(0.5)
        return Slow(n=1)
    return run
'''


def test_two_processes_build_once(tmp_path):
    (tmp_path / "crossflow.py").write_text(PROJECT)
    code = "import pycrossflow; print(pycrossflow.load().get('slow').n)"
    src = str(Path(__file__).resolve().parents[1])
    env = {"PYTHONPATH": src, "PATH": "/usr/bin:/bin"}
    procs = [subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    outs = [p.communicate(timeout=30) for p in procs]
    assert [o[0].strip() for o in outs] == ["1", "1"], outs
    assert len((tmp_path / "calls.txt").read_text().split()) == 1


def test_store_env_override(tmp_path, monkeypatch, proj):
    flow, ns = proj
    monkeypatch.setenv("CROSSFLOW_STORE", str(tmp_path / "shared"))
    e = flow.get(ns.Elf)
    assert e.out.is_relative_to(tmp_path / "shared/store")


def test_gc_keeps_reachable_closure(proj, tmp_path):
    flow, ns = proj
    st = Store(flow.root)
    flow.get(ns.Simulator)                       # filelist A1 <- simulator S1
    a1 = node_of(flow, ns.Filelist)
    s1 = node_of(flow, ns.Simulator)
    edit(tmp_path / "rtl/turvo32/core.sv", "v2")
    flow.get(ns.Filelist)                        # A2 is latest; S1 still needs A1
    a2 = node_of(flow, ns.Filelist)
    flow.get(ns.Elf)
    e1 = node_of(flow, ns.Elf)
    edit(tmp_path / "sw/bench/coremark.c", "v2")
    flow.get(ns.Elf)                             # E1 superseded by E2, unreachable
    e2 = node_of(flow, ns.Elf)
    (st.dir / "deadbeef" / "debris").mkdir(parents=True)
    (st.base / "failed/x").mkdir(parents=True)
    kept, removed = st.gc()
    exists = lambda n, fp: (st.dir / n.id / fp).exists()
    assert exists(a1, a1.chosen_fp) and exists(a2, a2.fp) and exists(s1, s1.fp) and exists(e2, e2.fp)
    assert a1.chosen_fp != a2.fp
    assert not exists(e1, e1.chosen_fp) and e1.chosen_fp != e2.fp
    assert not (st.dir / "deadbeef").exists() and not (st.base / "failed").exists()
    assert removed == 2 and kept == 4
    assert flow.sweep(ns.Simulator, stale="reuse")  # still loadable after gc


def test_store_is_build_and_never_a_source(tmp_path, capsys):
    from pycrossflow import Artifact, Flow, sh
    flow = Flow()
    flow.root = tmp_path
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.c").write_text("int a;\n")

    class Gen(Artifact):
        copy: Path

    @flow.rule(Gen)
    def gen(c):
        srcs = c.files("**/*.c")                 # from the root: reaches build/ unless kept out
        def run(out):
            (out / "copy.c").write_text("".join(p.read_text() for p in srcs))
            return Gen(copy=out / "copy.c")
        return run
    first = flow.get(Gen)
    assert first.copy.parent.parent.parent == tmp_path / "build/store"
    (n,) = flow.plan(Gen)
    assert n.status == "fresh" and n.paths == [tmp_path / "src/a.c"]   # its own output isn't an input


def test_files_outside_the_project_hash_the_same_wherever_it_is(tmp_path):
    """A PDK's path is the same on every machine, the way there from the project isn't. A pattern
    that says how to get there keeps doing so: `../ip` goes along with the project."""
    (tmp_path / "pdk").mkdir()
    (tmp_path / "pdk/x.lib").write_text("lib")

    class R(Artifact):
        n: int

    def plan(root, *globs):
        for f in ("rtl/x.sv", "../ip/y.sv"):
            (root / f).parent.mkdir(parents=True, exist_ok=True)
            (root / f).write_text(f)
        flow = Flow()
        flow.root = root

        @flow.rule(R)
        def r(c):
            c.files(*globs)
            return lambda out: R(n=0)
        flow.get(R)
        assert flow.plan(R)[0].status == "fresh"
        return flow.plan(R)[0]
    globs = (f"{tmp_path}/pdk/*.lib", "rtl/*.sv", "../ip/*.sv")
    a, b = plan(tmp_path / "a/soc", *globs), plan(tmp_path / "b/c/d/soc", *globs)
    assert set(a.file_hashes) == {"../ip/y.sv", f"{tmp_path}/pdk/x.lib", "rtl/x.sv"}
    assert (a.id, a.fp) == (b.id, b.fp)
    inside = plan(tmp_path / "a/soc", f"{tmp_path}/a/soc/rtl/*.sv")
    assert set(inside.file_hashes) == {"rtl/x.sv"}      # in the project, however it was named
