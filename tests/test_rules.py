"""M2: artifacts, rule registration and selection, plan context, sealing, ids, planning."""
import threading
import time
from pathlib import Path

import pytest

from pycrossflow import (Artifact, ConfigError, Flow, FlowError, Group, NotApplicable, Params)
from pycrossflow.engine import Engine
from conftest import make_project, plan


# ---- artifacts --------------------------------------------------------------------

def test_artifact_fields_validated():
    class Fl(Artifact):
        top: str
        files: list[Path]
        n: int = 3

    a = Fl(top="t", files=[Path("x")])
    assert a.n == 3 and a.top == "t" and a.out is None
    with pytest.raises(TypeError, match="missing field 'top'"):
        Fl(files=[])
    with pytest.raises(TypeError, match=r"unknown field 'tpo' \(did you mean 'top'\?\)"):
        Fl(tpo="t", files=[])
    with pytest.raises(TypeError, match="Fl.files must be list"):
        Fl(top="t", files="x")
    with pytest.raises(TypeError, match="Fl.n must be int"):
        Fl(top="t", files=[], n="3")


def test_artifact_kind_names_and_reserved():
    class ClosedBitstream(Artifact):
        bit: Path

    class Custom(Artifact, name="my_kind"):
        x: int

    assert ClosedBitstream._xf_kind == "closed_bitstream" and Custom._xf_kind == "my_kind"

    class Bad(Artifact):
        out: Path

    flow = Flow()
    with pytest.raises(FlowError, match="'out' is reserved"):
        flow.rule(Bad)(lambda c: None)

    class Bad2(Artifact):
        s: set

    with pytest.raises(FlowError, match="type set"):
        flow.rule(Bad2)(lambda c: None)


def test_duplicate_kind_name_rejected():
    flow = Flow()

    class A(Artifact, name="thing"):
        x: int

    class B(Artifact, name="thing"):
        x: int

    flow.rule(A)(lambda c: None)
    with pytest.raises(FlowError, match="kind name 'thing' is used by A and B"):
        @flow.rule(B)
        def other(c):
            pass


def test_unknown_resource_and_bad_when():
    flow = Flow(resources={"vivado": 1})

    class A(Artifact):
        x: int

    with pytest.raises(FlowError, match=r"unknown resource 'vivdo' \(did you mean 'vivado'\?\)"):
        flow.rule(A, resources={"vivdo": 1})(lambda c: None)
    with pytest.raises(FlowError, match="must be a variant class or a callable"):
        flow.rule(A, when=A)(lambda c: None)


# ---- ids: projection and sensitivity -----------------------------------------------

def test_projection_elf_shared_across_cpus_and_icaches(proj):
    flow, ns = proj
    ids = {plan(flow, ns.Elf, cpu=cpu, cpu__icache=ic).id
           for cpu in ("turvo32", "picorv32") for ic in (1024, 2048, 4096, 8192)}
    assert len(ids) == 1
    assert plan(flow, ns.Elf, sw__bench="dhry").id not in ids


def test_iss_cycles_shared_across_cpus(proj):
    flow, ns = proj
    eng = Engine(flow)
    s = flow.schema()
    nodes = {eng.plan(ns.Cycles, s.point({"cpu": c, "cpu.icache": i, "exec": "iss"}))
             for c in ("turvo32", "picorv32") for i in (1024, 4096)}
    assert len(nodes) == 1
    ver = {eng.plan(ns.Cycles, s.point({"cpu": c, "cpu.icache": i})).id
           for c in ("turvo32", "picorv32") for i in (1024, 4096)}
    assert len(ver) == 4


def test_id_changes_with_read_value_and_dep_id_not_unread(proj):
    flow, ns = proj
    base = plan(flow, ns.Simulator)
    assert plan(flow, ns.Simulator, cpu__icache=1024).id != base.id      # dep id changed
    assert plan(flow, ns.Filelist, cpu__icache=1024).id != plan(flow, ns.Filelist).id  # read value
    assert plan(flow, ns.Simulator, sw__flags="-O3").id == base.id       # unread field
    assert plan(flow, ns.Simulator, target="arty_a7").id == base.id
    fl = plan(flow, ns.Filelist)
    assert fl.reads == {"cpu.top": "turvo32_top", "cpu.rtl": "rtl/turvo32", "cpu.icache": 4096}


def test_id_changes_with_property_value(proj):
    flow, ns = proj
    a = plan(flow, ns.Bitstream)
    b = plan(flow, ns.Bitstream, tools__vivado="2023.1")
    assert a.id != b.id
    assert b.reads["tools.vivado_bin"] == "/opt/vivado/2023.1/bin/vivado"
    assert "tools.vivado" not in b.reads


def simple_flow(root, *, version=0, pattern="src/*.c", prop_suffix="", reads_flag=True):
    flow = Flow()
    flow.root = root

    @flow.config
    class P(Params):
        n: int = 1
        m: int = 2

        @property
        def tool(self) -> str:
            return f"tool-{self.n}{prop_suffix}"

    class A(Artifact):
        x: int

    @flow.rule(A, version=version, name="a")
    def a(c):
        n = c[P].n if reads_flag else 0
        tool = c[P].tool
        c.files(pattern)
        return lambda out: A(x=n)
    return flow, A


def test_id_changes_with_version_glob_and_property_code(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.c").write_text("x")
    base = plan(*simple_flow(tmp_path)).id
    assert plan(*simple_flow(tmp_path)).id == base
    assert plan(*simple_flow(tmp_path, version=1)).id != base
    assert plan(*simple_flow(tmp_path, pattern="src/**/*.c")).id != base
    assert plan(*simple_flow(tmp_path, prop_suffix="-new")).id != base   # property code -> value
    flow, A = simple_flow(tmp_path)
    assert plan(flow, A, p__m=5).id == base                               # unread field


# ---- rule selection --------------------------------------------------------------

def test_when_variant_class_selection_and_na(proj):
    flow, ns = proj
    assert plan(flow, ns.Bitstream, target="arty_a7").rule.name.endswith("implement")
    with pytest.raises(NotApplicable, match="no rule for bitstream applies.*implement \\(when=Fpga\\)"):
        plan(flow, ns.Bitstream, target="sky130")
    assert plan(flow, ns.Simulator, exec="iss").rule.name.endswith("iss")


def test_view_of_wrong_variant_errors(proj):
    flow, ns = proj

    class Probe(Artifact):
        part: str

    @flow.rule(Probe)
    def probe(c):
        part = c[ns.Fpga].part
        return lambda out: Probe(part=part)

    assert plan(flow, Probe).reads == {"target.part": "xc7a200t"}
    with pytest.raises(ConfigError, match=r"c\[Fpga\]: the selected variant of 'target' is 'sky130'.*when=Fpga"):
        plan(flow, Probe, target="sky130")


def test_when_callable_and_list(proj):
    flow, ns = proj

    class Big(Artifact):
        x: int

    @flow.rule(Big, when=[ns.Fpga, lambda v: v["cpu.icache"] >= 4096])
    def big(c):
        return lambda out: Big(x=1)

    assert plan(flow, Big).reads == {}                                 # when reads are untracked
    with pytest.raises(NotApplicable):
        plan(flow, Big, cpu__icache=1024)
    with pytest.raises(NotApplicable):
        plan(flow, Big, target="sky130")


def test_ambiguous_rules_error(proj):
    flow, ns = proj

    @flow.rule(ns.Simulator, when=lambda v: True, name="always")
    def always(c):
        return lambda out: None

    with pytest.raises(FlowError, match="all produce simulator.*disjoint"):
        plan(flow, ns.Simulator)


def test_unknown_kind_error(proj):
    flow, ns = proj
    with pytest.raises(FlowError, match=r"unknown kind 'cylces' \(did you mean 'cycles'\?\)"):
        flow.kind("cylces")


def test_na_propagates_and_optional(proj):
    flow, ns = proj

    class Report(Artifact):
        has_bit: bool

    @flow.rule(Report)
    def report(c):
        bit = c.need(ns.Bitstream, optional=True)
        has = bit is not None
        return lambda out: Report(has_bit=has)

    class Strict(Artifact):
        x: int

    @flow.rule(Strict)
    def strict(c):
        c.need(ns.Bitstream)
        return lambda out: Strict(x=1)

    assert len(plan(flow, Report).deps) == 1
    assert plan(flow, Report, target="sky130").deps == []
    with pytest.raises(NotApplicable, match="needs bitstream: no rule"):
        plan(flow, Strict, target="sky130")


def test_skip(proj):
    flow, ns = proj

    class S(Artifact):
        x: int

    @flow.rule(S)
    def s(c):
        if c["cpu.icache"] == 0:
            c.skip("no cache")
        return lambda out: S(x=1)

    with pytest.raises(NotApplicable, match="no cache"):
        plan(flow, S, cpu="picorv32")


def test_override_with_groups_sugar(proj):
    flow, ns = proj

    class Both(Artifact):
        x: int

    @flow.rule(Both)
    def both(c):
        a = c.need(ns.Filelist, cpu="picorv32")
        b = c.need(ns.Filelist, {"cpu": ns.Turvo32, "cpu.icache": 1})
        return lambda out: Both(x=1)

    n = plan(flow, Both)
    assert [d.reads["cpu.top"] for d in n.deps] == ["picorv32", "turvo32_top"]
    assert n.deps[1].reads["cpu.icache"] == 1


# ---- sealing and run results -------------------------------------------------------

def test_context_and_views_sealed_after_plan(proj):
    flow, ns = proj

    class Leak(Artifact):
        x: str

    @flow.rule(Leak)
    def leak(c):
        mode = c.peek("cpu.top")  # fine during plan
        cpu = c[ns.Cpu]
        return lambda out: Leak(x=cpu.top)

    with pytest.raises(FlowError, match=r"c\[Cpu\].top \(key 'cpu.top'\) read after plan returned; read it during plan"):
        flow.get(Leak)

    class Leak2(Artifact):
        x: int

    @flow.rule(Leak2)
    def leak2(c):
        return lambda out: Leak2(x=len(c.need(ns.Elf).elf.name))

    with pytest.raises(FlowError, match=r"c.need\(\) used after plan returned"):
        flow.get(Leak2)

    class Leak3(Artifact):
        x: int

    @flow.rule(Leak3)
    def leak3(c):
        return lambda out: Leak3(x=c["cpu.icache"])

    with pytest.raises(FlowError, match=r"c\['cpu.icache'\] \(key 'cpu.icache'\) read after plan"):
        flow.get(Leak3)


def test_dep_not_readable_during_plan(proj):
    flow, ns = proj

    class Peek(Artifact):
        x: str

    @flow.rule(Peek)
    def peek(c):
        top = c.need(ns.Filelist).top
        return lambda out: Peek(x=top)

    with pytest.raises(FlowError, match=r"not built yet.*c.value\(\)"):
        plan(flow, Peek)


def test_run_returning_wrong_type_raises(proj):
    flow, ns = proj

    class W(Artifact):
        x: int

    @flow.rule(W)
    def w(c):
        return lambda out: ns.Elf(elf=out)

    with pytest.raises(FlowError, match="returned Elf.*expected a W"):
        flow.get(W)


def test_plan_must_return_callable(proj):
    flow, ns = proj

    class R(Artifact):
        x: int

    @flow.rule(R)
    def r(c):
        return R(x=1)

    with pytest.raises(FlowError, match="must return the run callable"):
        plan(flow, R)


# ---- planning: cycles, memoization, dedupe --------------------------------------------

def test_dependency_cycle_error(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    class A(Artifact):
        x: int

    class B(Artifact):
        x: int

    @flow.rule(A)
    def a(c):
        c.need(B)
        return lambda out: A(x=1)

    @flow.rule(B)
    def b(c):
        c.need(A)
        return lambda out: B(x=1)

    with pytest.raises(FlowError, match="dependency cycle: a -> b -> a"):
        plan(flow, A)


def test_cross_thread_cycle_detected(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    @flow.config
    class P(Params):
        n: int = 0

    class A(Artifact):
        x: int

    class B(Artifact):
        x: int

    @flow.rule(A)
    def a(c):
        time.sleep(0.05)
        c.need(B)
        return lambda out: A(x=1)

    @flow.rule(B)
    def b(c):
        time.sleep(0.05)
        c.need(A)
        return lambda out: B(x=1)

    eng = Engine(flow)
    p = flow.schema().point({})
    errs = []

    def go(k):
        try:
            eng.plan(k, p)
        except FlowError as e:
            errs.append(str(e))
    ts = [threading.Thread(target=go, args=(k,)) for k in (A, B)]
    [t.start() for t in ts]
    [t.join(5) for t in ts]
    assert not any(t.is_alive() for t in ts)
    assert len(errs) == 2 and all("dependency cycle" in e for e in errs)


def test_concurrent_planning_memoized_and_deduplicated(proj):
    flow, ns = proj
    planned = []

    class Slow(Artifact):
        x: int

    @flow.rule(Slow)
    def slow(c):
        planned.append(1)
        time.sleep(0.05)
        e = c.need(ns.Elf)
        return lambda out: Slow(x=1)

    eng = Engine(flow)
    s = flow.schema()
    pts = [s.point({"cpu": c}) for c in ("turvo32", "picorv32")] * 4
    rows = eng.run(Slow, pts)
    assert len(planned) == 2                       # memoized per (kind, point)
    assert len({id(n) for _, n, _ in rows}) == 1   # same id -> same node
    assert ns.calls["elf"] == 1
