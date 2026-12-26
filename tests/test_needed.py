"""Only what something needs is built: a dep that isn't up to date is left alone when everything
built from it is (SPEC 5.3)."""
import shutil
from pathlib import Path

import pytest

from pycrossflow import Artifact, Flow, FlowError, Infeasible
from pycrossflow.cli import _summary
from pycrossflow.engine import Engine
from pycrossflow.rules import code_hash
from pycrossflow.store import Store


class Gen(Artifact):
    v: Path


class Lib(Artifact):
    text: str


class Net(Artifact):
    text: str


class Wrap(Artifact):
    v: Path           # Gen's file, passed on
    cmd: list[str]    # the same inside a command


class Report(Artifact):
    text: str


@pytest.fixture
def make(tmp_path):
    """make(...) -> (flow, runs): gen, lib -> net -> report and gen -> wrap -> report2, over one
    source file each. `runs` lists what ran, across the flows made."""
    runs: list[str] = []
    for f in ("gen", "lib", "report"):
        (tmp_path / f"{f}.txt").write_text(f"{f}1")

    def build(*, sticky=False, fail=(), infeasible=()):
        flow = Flow()
        flow.root = tmp_path

        def ran(name):
            runs.append(name)
            if name in fail:
                raise RuntimeError(f"{name} is broken")
            if name in infeasible:
                raise Infeasible(f"{name} can't be")

        @flow.rule(Gen)
        def gen(c):
            (src,) = c.files("gen.txt")

            def run(out):
                ran("gen")
                (out / "gen.v").write_text(src.read_text())
                return Gen(v=out / "gen.v")
            return run

        @flow.rule(Lib)
        def lib(c):
            (src,) = c.files("lib.txt")

            def run(out):
                ran("lib")
                return Lib(text=src.read_text())
            return run

        @flow.rule(Net, sticky=sticky)
        def net(c):
            g, li = c.need(Gen), c.need(Lib)

            def run(out):
                ran("net")
                return Net(text=f"{g.v.read_text()} {li.text}")
            return run

        @flow.rule(Wrap)
        def wrap(c):
            g = c.need(Gen)

            def run(out):
                ran("wrap")
                return Wrap(v=g.v, cmd=["sim", f"+file={g.v}"])
            return run

        @flow.rule(Report)
        def report(c):
            n, w = c.need(Net), c.need(Wrap)
            (src,) = c.files("report.txt")

            def run(out):
                ran("report")
                return Report(text=f"{src.read_text()}: {n.text} {w.v.read_text()}")
            return run
        return flow
    return build, runs, tmp_path


def drop(root, flow, kind):
    """Delete `kind`'s stored builds."""
    n, = [n for n in flow.plan(kind) if n.kind is kind]
    shutil.rmtree(Store(root).dir / n.id)


def actions(flow, kind, **opts):
    return {n.kind._xf_kind: (n.status, n.action) for n in flow.plan(kind, **opts)}


def test_deps_of_what_is_fresh_are_not_built(make, capsys):
    build, runs, root = make
    flow = build()
    flow.get(Net)
    drop(root, flow, Lib)
    drop(root, flow, Gen)
    runs.clear()
    assert actions(flow, Net) == {"gen": ("missing", "skip"), "lib": ("missing", "skip"), "net": ("fresh", "use")}
    assert flow.get(Net).text == "gen1 lib1" and runs == []
    eng = Engine(flow)
    eng.run(Net, [flow.schema().point({})])
    assert {n.kind._xf_kind: n.final() for n in eng.graph()} == {"gen": "skipped", "lib": "skipped", "net": "fresh"}
    assert _summary(eng) == [] and "0 built, 1 fresh, 2 skipped" in capsys.readouterr().err
    assert Store(root).gc() == (1, 0)                               # the two aren't there to be kept
    assert flow.get(Lib).text == "lib1" and runs == ["lib"]        # asked for: built


def test_a_build_gets_its_own_deps_but_not_theirs(make):
    build, runs, root = make
    flow = build()
    flow.get(Report)
    drop(root, flow, Lib)
    (root / "report.txt").write_text("report2")
    runs.clear()
    assert actions(flow, Report)["lib"] == ("missing", "skip")
    assert flow.get(Report).text == "report2: gen1 lib1 gen1" and runs == ["report"]
    drop(root, flow, Net)                                           # now net is needed, and so is lib
    (root / "report.txt").write_text("report3")
    runs.clear()
    plan = actions(flow, Report)
    assert plan["net"] == plan["lib"] == ("missing", "build") and plan["gen"] == ("fresh", "use")
    assert flow.get(Report).text.startswith("report3") and runs == ["lib", "net", "report"]


def test_an_entry_a_used_artifact_points_into_is_needed(make):
    build, runs, root = make
    flow = build()
    flow.get(Report)
    drop(root, flow, Gen)
    runs.clear()
    assert flow.get(Report) and runs == []                          # it holds no such path itself
    assert actions(flow, Wrap) == {"gen": ("missing", "build"), "wrap": ("fresh", "use")}
    assert flow.get(Wrap).v.read_text() == "gen1" and runs == ["gen"]          # asked for
    drop(root, flow, Gen)
    (root / "report.txt").write_text("report2")
    runs.clear()
    assert flow.get(Report).text == "report2: gen1 lib1 gen1" and runs == ["gen", "report"]   # read by a build


def test_a_path_inside_a_string_counts_too(tmp_path):
    flow, runs = Flow(), []
    flow.root = tmp_path

    class Bin(Artifact):
        exe: Path

    class Sim(Artifact):
        cmd: list[str]

    @flow.rule(Bin)
    def bin_(c):
        def run(out):
            runs.append("bin")
            (out / "sim").write_text("")
            return Bin(exe=out / "sim")
        return run

    @flow.rule(Sim)
    def sim(c):
        b = c.need(Bin)
        return lambda out: Sim(cmd=["run", f"--exe={b.exe}"])
    flow.get(Sim)
    drop(tmp_path, flow, Bin)
    assert Path(flow.get(Sim).cmd[1].removeprefix("--exe=")).exists() and runs == ["bin", "bin"]


def test_what_a_used_artifact_points_into_failing_blocks_it(make):
    build, runs, root = make
    build().get(Wrap)
    drop(root, build(), Gen)
    ((_, r),) = build(fail=["gen"]).sweep(Wrap)
    assert r.status == "blocked" and "gen is broken" in r.reason


def test_a_reused_sticky_build_needs_nothing(make, capsys):
    build, runs, root = make
    flow = build(sticky=True)
    flow.get(Net)
    (root / "lib.txt").write_text("lib2")
    runs.clear()
    assert actions(flow, Net) == {"gen": ("fresh", "use"), "lib": ("stale", "skip"), "net": ("stale", "reuse")}
    capsys.readouterr()
    assert flow.get(Net).text == "gen1 lib1" and runs == []
    assert capsys.readouterr().err.count("reusing stale net") == 1
    assert flow.get(Net, stale="rebuild").text == "gen1 lib2" and runs == ["lib", "net"]


def test_the_warning_about_a_stale_dep_stays(make, capsys):
    """report is fresh only because net is reused: that must be said, although nothing runs."""
    build, runs, root = make
    flow = build(sticky=True)
    flow.get(Report)
    (root / "lib.txt").write_text("lib2")
    capsys.readouterr(), runs.clear()
    assert flow.get(Report).text == "report1: gen1 lib1 gen1" and runs == []
    assert capsys.readouterr().err.count("reusing stale net") == 1


def test_rebuild_reaches_deps_nothing_needs(make):
    build, runs, root = make
    flow = build()
    flow.get(Report)
    runs.clear()
    assert actions(flow, Report, force=["lib"])["lib"] == ("fresh", "build")
    flow.get(Report, force=["lib"])                                 # same inputs: same fp, so net stays fresh
    assert runs == ["lib"]
    ((_, r),) = build(fail=["lib"]).sweep(Report, force=["lib"])
    assert r.status == "blocked" and "lib is broken" in r.reason
    drop(root, flow, Lib)
    runs.clear()
    assert flow.get(Report, renew=True) and runs == []              # --rebuild: what's stale, not what's missing


def test_an_infeasible_dep_spares_the_others(make):
    build, runs, root = make
    flow = build(infeasible=["gen"])
    assert flow.sweep(Gen)[0][1].status == "infeasible"
    runs.clear()
    assert flow.sweep(Net)[0][1].status == "infeasible" and runs == []


def test_a_failed_dep_nothing_needs_blocks_nothing(make):
    build, runs, root = make
    build().get(Net)
    drop(root, build(), Lib)
    assert build(fail=["lib"]).sweep(Lib)[0][1].status == "failed"
    runs.clear()
    assert build(fail=["lib"]).get(Net).text == "gen1 lib1" and runs == []


def test_value_of_a_fresh_dep_builds_nothing(make):
    build, runs, root = make
    flow = build()

    class Pick(Artifact):
        text: str

    @flow.rule(Pick)
    def pick(c):
        text = c.value(Net).text
        return lambda out: Pick(text=text)
    flow.get(Net)
    drop(root, flow, Lib)
    runs.clear()
    assert flow.get(Pick).text == "gen1 lib1" and runs == []


def test_one_dep_of_both_a_fresh_and_a_new_artifact_is_built_once(make):
    build, runs, root = make
    flow = build()

    class All(Artifact):
        text: str

    @flow.rule(All)
    def all_(c):
        n, li = c.need(Net), c.need(Lib)
        return lambda out: All(text=f"{n.text} {li.text}")
    flow.get(Net)
    drop(root, flow, Lib)
    runs.clear()
    assert flow.get(All).text == "gen1 lib1 lib1" and runs == ["lib"]


def test_an_undecidable_node_fails_its_dependents(make, monkeypatch):
    build, runs, root = make
    monkeypatch.setattr("pycrossflow.engine.file_hash", lambda p: (_ for _ in ()).throw(OSError("gone")))
    ((_, r),) = build().sweep(Net)
    assert r.status == "blocked" and "gone" in r.reason and runs == []
    with pytest.raises(FlowError):
        build().get(Net)


# ---- the code hash is the same on every Python version ------------------------------------

def _sample(c, *paths, flag: bool = False, **more):
    """A docstring, which doesn't count."""
    import os.path as p
    both = {**more, "none": None, 1: [], "t": ()}

    class Local:
        """Neither does this one."""

    async def inner(x, /, *, y=None):
        async with x as z:
            yield z
        return
    try:
        out = [f"{a!r:>{len(a)}}{b=}" for a, b in zip(paths, paths) if a if b]
    except* ValueError:
        raise
    match both:
        case {"none": None, **rest} if (n := len(rest)) > 1:
            return lambda: p.join("a", *out)[1:-1:2]
        case [1, *_] | Local():
            pass
    x: int
    return


def test_code_hash_does_not_depend_on_the_python_version():
    """The value Python 3.13's own ast.dump() gives; 3.11 and 3.12 write empty lists out."""
    assert code_hash(_sample) == "641c6220d93ba94e43de"
