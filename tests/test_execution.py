"""M4: resource-aware execution, sh and logging, keep-going, failed/, dynamic deps."""
import contextlib
import re
import sys
import threading
import time

import pytest

import pycrossflow
from pycrossflow import Artifact, CommandFailed, Flow, FlowError, Outcome, Params, sh
from pycrossflow.engine import Engine


def counting_flow(root, caps, demands):
    """Kinds J0..Jn each with resources `demands[i]`; runs record peak resource usage."""
    flow = Flow(resources=caps)
    flow.root = root
    used = dict.fromkeys(caps, 0)
    peak = dict.fromkeys(caps, 0)
    lock = threading.Lock()

    @flow.config
    class P(Params):
        i: int = 0

    kinds = []
    for n, demand in enumerate(demands):
        K = type(f"J{n}", (Artifact,), {"__annotations__": {"i": int}})

        def rule(c, K=K, demand=demand):
            i = c["p.i"]

            def run(out):
                with lock:
                    for k, v in demand.items():
                        used[k] += v
                        peak[k] = max(peak[k], used[k])
                time.sleep(0.02)
                with lock:
                    for k, v in demand.items():
                        used[k] -= v
                return K(i=i)
            return run
        flow.rule(K, resources=demand, name=f"j{n}")(rule)
        kinds.append(K)
    return flow, kinds, peak


def test_resource_capacities_never_exceeded(tmp_path):
    caps = {"cpu": 4, "lic": 1}
    flow, kinds, peak = counting_flow(tmp_path, caps, [{"cpu": 2}, {"cpu": 1, "lic": 1}, {"cpu": 1}])

    class All(Artifact):
        n: int

    @flow.rule(All, resources={})
    def everything(c):
        deps = [c.need(k, {"p.i": i}) for k in kinds for i in range(6)]
        return lambda out: All(n=len(deps))

    assert flow.get(All).n == 18
    assert peak["cpu"] <= 4 and peak["lic"] <= 1
    assert peak["cpu"] >= 2  # there was parallelism


def test_print_in_a_run_goes_to_its_log(tmp_path, capsys):
    flow = Flow()
    flow.root = tmp_path

    class A(Artifact):
        x: int

    @flow.rule(A)
    def a(c):
        x = c["p.x"]

        def run(out):
            print("printed by the run")
            print("warned by the run", file=sys.stderr)
            if x:
                raise RuntimeError("broken")
            return A(x=x)
        return run

    @flow.config
    class P(Params):
        x: int = 0

    r = flow.get(A)
    log = (r.out / "crossflow.log").read_text()
    assert log == "printed by the run\nwarned by the run\n"
    out, err = capsys.readouterr()
    assert "by the run" not in out + err and "build a " in err          # progress stays on the terminal
    assert flow.sweep(A, {"p.x": 1})[0][1].status == "failed"
    err = capsys.readouterr().err
    assert "FAILED a " in err and "| printed by the run" in err and "| RuntimeError: broken" in err
    print("printed outside a job")
    assert capsys.readouterr().out == "printed outside a job\n"


def test_tool_version_first_line_or_missing(tmp_path, monkeypatch):
    from pycrossflow import tool_version
    tool = tmp_path / "bin/xf-tool"
    tool.parent.mkdir()
    tool.write_text('#!/bin/sh\necho\ncat "$(dirname "$0")/version" >&2\n')
    tool.chmod(0o755)
    (tmp_path / "bin/version").write_text("xf-tool 1.2\nmore\n")
    tool_version.cache_clear()
    assert tool_version(str(tool), "--version") == "xf-tool 1.2"
    assert tool_version(str(tmp_path / "bin/none")) == "missing"
    (tmp_path / "bin/version").write_text("xf-tool 1.3\n")
    assert tool_version(str(tool), "--version") == "xf-tool 1.2"       # cached per process
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj/crossflow.py").write_text("from pycrossflow import Flow\nflow = Flow()\n")
    pycrossflow.load(tmp_path / "proj/crossflow.py")                     # load() clears the cache
    assert tool_version(str(tool), "--version") == "xf-tool 1.3"


def test_jobs_sets_cpu_capacity(tmp_path):
    flow, kinds, peak = counting_flow(tmp_path, {"cpu": 8}, [{"cpu": 1}])
    flow.sweep(kinds[0], {"p.i": list(range(8))}, jobs=2)
    assert peak["cpu"] <= 2


def test_oversized_demand_clamped_runs_alone(tmp_path, capsys):
    flow, kinds, peak = counting_flow(tmp_path, {"cpu": 2}, [{"cpu": 5}, {"cpu": 1}])
    flow.sweep(kinds[0], {"p.i": [1, 2]})
    assert peak["cpu"] == 5  # declared demand 5 each: never two at once (that would be 10)
    assert capsys.readouterr().err.count("demand cpu=5 exceeds capacity 2; clamped") == 1


def recording_hold(log, fail=None):
    """A `Flow(hold=)` that logs ("enter"/"exit", demand, label); raises for labels starting with `fail`."""
    @contextlib.contextmanager
    def hold(demand, label):
        if fail and label.startswith(fail):
            raise RuntimeError("pool unusable")
        log.append(("enter", demand, label))
        try:
            yield
        finally:
            log.append(("exit", demand, label))
    return hold


def test_hold_wraps_each_build_with_its_declared_demand(tmp_path):
    log = []
    flow = Flow(resources={"cpu": 2, "lic": 1}, hold=recording_hold(log))
    flow.root = tmp_path
    inside = {}

    @flow.config
    class P(Params):
        i: int = 0

    class Big(Artifact):
        i: int

    class Small(Artifact):
        i: int

    class Top(Artifact):
        n: int

    @flow.rule(Big, resources={"cpu": 4, "lic": 1})     # above the local capacity: clamped there only
    def big(c):
        i = c["p.i"]

        def run(out):
            inside["big"] = [e for e, _, label in log if label.startswith("big ")] == ["enter"]
            return Big(i=i)
        return run

    @flow.rule(Small)
    def small(c):
        i = c["p.i"]
        return lambda out: Small(i=i)

    @flow.rule(Top, resources={})
    def top(c):
        b, s = c.need(Big), c.need(Small)
        return lambda out: Top(n=b.i + s.i)

    flow.plan(Top, {"p.i": 1})
    assert log == []                                    # a dry run holds nothing
    assert flow.get(Top, {"p.i": 1}).n == 2
    assert inside == {"big": True}                      # the run happens inside the hold
    held = sorted(((e, d, label.split()[0]) for e, d, label in log), key=lambda h: (h[0], h[2]))
    assert held == [("enter", {"cpu": 4, "lic": 1}, "big"), ("enter", {"cpu": 1}, "small"),
                    ("exit", {"cpu": 4, "lic": 1}, "big"), ("exit", {"cpu": 1}, "small")]   # not top: no demand
    label = next(label for _, _, label in log if label.startswith("big "))
    assert re.fullmatch(r"big [0-9a-f]{12} Point\(p\.i=1\)", label)
    log.clear()
    flow.get(Top, {"p.i": 1})
    assert log == []                                    # fresh results hold nothing


def test_hold_can_limit_below_the_local_capacity(tmp_path):
    flow, kinds, peak = counting_flow(tmp_path, {"cpu": 4, "lic": 4}, [{"cpu": 1, "lic": 1}])
    pool = threading.BoundedSemaphore(1)                # what other processes leave of `lic`

    @contextlib.contextmanager
    def hold(demand, label):
        with pool:
            yield
    flow.hold = hold
    flow.sweep(kinds[0], {"p.i": list(range(6))})
    assert peak["lic"] == 1


def test_a_hold_that_raises_fails_the_build_and_blocks_dependents(proj, tmp_path, capsys):
    flow, ns = proj
    log = []
    flow.hold = recording_hold(log, fail="filelist ")
    rows = dict((p.sel.get("exec", "verilator"), r) for p, r in flow.sweep(ns.Cycles, {"exec": "*"}))
    assert rows["iss"].cycles > 0                       # independent work continued
    assert rows["verilator"].status == "blocked" and "hold raised RuntimeError: pool unusable" in rows["verilator"].reason
    assert re.search(r"FAILED filelist [0-9a-f]{12}: hold raised RuntimeError: pool unusable", capsys.readouterr().err)
    assert ns.calls["filelist"] == 0 and not (tmp_path / "build/failed").exists()   # nothing was prepared
    assert sorted((label.split()[0], e) for e, _, label in log) == [
        (k, e) for k in ("cycles", "elf", "simulator") for e in ("enter", "exit")]   # labels name the kind


def test_hold_must_be_callable():
    with pytest.raises(FlowError, match="hold= must be a callable returning a context manager"):
        Flow(hold=threading.Lock())   # type: ignore[arg-type]


def test_failure_blocks_only_dependents(proj, tmp_path):
    flow, ns = proj

    class Flaky(Artifact):
        x: int

    @flow.rule(Flaky)
    def flaky(c):
        bench = c["sw.bench"]

        def run(out):
            if bench == "dhry":
                raise RuntimeError("license server down")
            return Flaky(x=1)
        return run

    class Uses(Artifact):
        x: int

    @flow.rule(Uses)
    def uses(c):
        f, e = c.need(Flaky), c.need(ns.Elf)
        return lambda out: Uses(x=f.x)

    rows = dict((p.sets["sw.bench"], r) for p, r in flow.sweep(Uses, {"sw.bench": "*"}))
    assert isinstance(rows["coremark"], Uses)
    assert rows["dhry"].status == "blocked" and "license server down" in rows["dhry"].reason
    assert ns.calls["elf"] == 2                     # independent work continued
    assert len(list((tmp_path / "build/failed").iterdir())) == 1


def test_a_rule_that_exits_fails_instead_of_hanging(proj, tmp_path):
    flow, ns = proj

    class Quits(Artifact):
        x: int

    @flow.rule(Quits)
    def quits(c):
        def run(out):
            sys.exit(3)
        return run
    done = []
    t = threading.Thread(target=lambda: done.append(flow.sweep(Quits, {})), daemon=True)
    t.start()
    t.join(10)
    assert done, "the request hung"
    ((_, r),) = done[0]
    assert r.status == "failed" and "SystemExit: 3" in r.reason
    assert len(list((tmp_path / "build/failed").iterdir())) == 1


def test_closure_loop_builds_exactly_seeds_0_to_k(proj):
    flow, ns = proj                                 # wns >= 0 from seed 3 on
    r = flow.get(ns.ClosedBitstream)
    assert r.seed == 3 and ns.calls["bitstream"] == 4
    seeds = sorted(m.meta["reads"]["impl.seed"] for m in [flow.get(ns.Bitstream, {"impl.seed": s}) for s in range(4)])
    assert seeds == [0, 1, 2, 3] and ns.calls["bitstream"] == 4
    assert flow.get(ns.ClosedBitstream) == r and ns.calls["bitstream"] == 4


def test_dynamic_dep_ids_feed_dependent_id(proj):
    flow, ns = proj
    nodes = flow.plan(ns.ClosedBitstream)          # dry run: needs seed 0 built first
    closed = [n for n in nodes if n.kind is ns.ClosedBitstream]
    assert closed == [] and ns.calls["bitstream"] == 0
    flow.get(ns.ClosedBitstream)
    closed = [n for n in flow.plan(ns.ClosedBitstream) if n.kind is ns.ClosedBitstream][0]
    assert len(closed.deps) == 4 and closed.status == "fresh"


def test_dry_run_reports_pending_dynamic(proj):
    flow, ns = proj
    rows = Engine(flow, dry=True).run(ns.ClosedBitstream, [flow.schema().point({})])
    (_, node, res), = rows
    assert node is None and res.status == "pending" and "dynamic dependency" in res.reason


def test_concurrent_requests_build_once(proj):
    flow, ns = proj
    rows = flow.sweep(ns.Cycles, {"cpu": ["turvo32", "picorv32"], "cpu.icache": [1024, 2048, 4096],
                                  "sw.bench": "*", "exec": ["verilator", "iss"]})
    assert len(rows) == 24 and all(isinstance(r, ns.Cycles) for _, r in rows)
    assert ns.calls["elf"] == 2                   # once per benchmark
    assert ns.calls["verilate"] == 6              # once per (cpu, icache)
    assert ns.calls["iss"] == 1                   # reads sw.isa only
    assert ns.calls["cycles"] == 6 * 2 + 2        # verilator sims x benches + shared iss rows


def test_sh_logs_and_raises(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    class L(Artifact):
        text: str

    @flow.rule(L)
    def logged(c):
        def run(out):
            sh(["echo", "hello"])
            text = sh(["sh", "-c", "echo captured; echo oops >&2"], capture=True)
            sh(["sh", "-c", "echo $XF_TEST"], env={"XF_TEST": "from-env"}, cwd=out)
            return L(text=text)
        return run

    r = flow.get(L)
    log = (r.out / "crossflow.log").read_text()
    assert r.text == "captured\n"
    assert "$ echo hello\nhello\n" in log and "captured" in log and "oops" in log and "from-env" in log

    class F(Artifact):
        x: int

    @flow.rule(F)
    def failing(c):
        def run(out):
            sh(["sh", "-c", "echo bad; exit 3"])
            return F(x=1)
        return run

    (_, res), = flow.sweep(F)
    assert res.status == "failed" and "CommandFailed: exit code 3" in res.reason
    with pytest.raises(CommandFailed, match="exit code 1"):
        sh(["false"])
