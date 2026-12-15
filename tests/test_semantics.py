"""Extra coverage for the semantics that must be exactly right: id vs fp, in-place builds,
implied selections, sealing of every context method, blocked propagation."""
import json

import pytest

from pycrossflow import Artifact, ConfigError, Flow, FlowError, Group, Params
from pycrossflow.store import Store


class A(Artifact):
    x: int


class B(Artifact):
    y: int


def flow_with(root, rule_factory, *, src="v1"):
    """A flow with params, a source file and the rule `rule_factory` returns, plus B <- A."""
    (root / "src").mkdir(exist_ok=True)
    if not (root / "src/a.txt").exists():
        (root / "src/a.txt").write_text(src)
    flow = Flow()
    flow.root = root

    @flow.config
    class P(Params):
        n: int = 1

    flow.rule(A, name="a")(rule_factory())

    @flow.rule(B, name="b")
    def b(c):
        a = c.need(A)
        return lambda out: B(y=a.x)
    return flow


def v1():
    def r(c):
        n = c["p.n"]
        c.files("src/*.txt")
        return lambda out: A(x=n)
    return r


def v1_comment():
    def r(c):
        # a comment and different formatting do not change the code hash
        n = c["p.n"]
        c.files(
            "src/*.txt")
        return lambda out: A(x=n)
    return r


def v2():
    def r(c):
        n = c["p.n"]
        c.files("src/*.txt")
        return lambda out: A(x=n + 1)
    return r


def nodes(flow, **spec):
    return {n.kind: n for n in flow.plan(B, spec)}


def v1_docstring():
    def r(c):
        """Docstrings don't change the code hash either."""
        n = c["p.n"]
        c.files("src/*.txt")
        return lambda out: A(x=n)
    return r


def test_code_change_makes_builds_outdated_not_stale(tmp_path, capsys):
    f1 = flow_with(tmp_path, v1)
    f1.get(B)
    n1 = nodes(f1)
    for same in (v1_comment, v1_docstring):
        n = nodes(flow_with(tmp_path, same))
        assert n[A].id == n1[A].id and n[A].fp == n1[A].fp and n[A].status == "fresh"
    # the rule's code changed, its inputs didn't: outdated, reused as it is
    n2 = nodes(flow_with(tmp_path, v2))
    assert n2[A].id == n1[A].id and n2[A].fp != n1[A].fp
    assert n2[A].status == "outdated" and n2[A].action == "reuse"
    assert n2[B].status == "fresh" and n2[B].fp == n1[B].fp   # B was built from that A: no cascade
    capsys.readouterr()
    assert flow_with(tmp_path, v2).get(B).y == 1
    assert "reused 1 outdated build (a " in capsys.readouterr().err
    # renewing rebuilds it, and B follows, its input having changed
    assert flow_with(tmp_path, v2).get(B, renew=True).y == 2
    n3 = nodes(flow_with(tmp_path, v2))
    assert n3[A].status == "fresh" and n3[B].status == "fresh"
    # an input changed: stale, rebuilt as before
    (tmp_path / "src/a.txt").write_text("v2")
    n4 = nodes(flow_with(tmp_path, v2))
    assert n4[A].status == "stale" and n4[A].action == "build"


def test_file_content_changes_fp_glob_changes_id(tmp_path):
    f = flow_with(tmp_path, v1)
    before = nodes(f)
    (tmp_path / "src/a.txt").write_text("v2")
    after = nodes(f)
    assert after[A].id == before[A].id and after[A].fp != before[A].fp
    (tmp_path / "src/b.txt").write_text("new file")
    assert nodes(f)[A].fp != after[A].fp                       # new match: new content hash entry
    assert nodes(f, **{"p.n": 2})[A].id != before[A].id        # read value -> id
    assert nodes(f, **{"p.n": 2})[B].id != before[B].id        # dep id -> dependent id


def test_build_happens_in_place_and_result_json_marks_completion(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    class Abs(Artifact):
        where: str

    @flow.rule(Abs)
    def absolute(c):
        def run(out):
            assert (out / "crossflow.log").exists() and not (out / "result.json").exists()
            return Abs(where=str(out))  # tools embed absolute paths
        return run

    a = flow.get(Abs)
    assert a.where == str(a.out) and (a.out / "result.json").exists()
    (n,) = flow.plan(Abs)
    (a.out / "result.json").unlink()                           # meta.json alone is not completion
    st = Store(tmp_path)
    assert st.complete(n.id) == set()
    (n2,) = flow.plan(Abs)
    assert n2.status == "missing" and n2.action == "build"
    assert flow.get(Abs).where == str(a.out)                   # rebuilt at the same place


def test_failed_build_leaves_latest_alone(tmp_path):
    root = tmp_path
    f = flow_with(root, v1)
    f.get(A)
    (n,) = [x for x in f.plan(A)]
    latest = (Store(root).dir / n.id / "latest").read_text()

    def boom():
        def r(c):
            c["p.n"]
            c.files("src/*.txt")

            def run(out):
                raise RuntimeError("x")
            return run
        return r
    (_, res), = flow_with(root, boom).sweep(A, renew=True)   # only the code changed: renew to build
    assert res.status == "failed"
    assert (Store(root).dir / n.id / "latest").read_text() == latest
    assert flow_with(root, v1).get(A).x == 1


def test_plan_failure_blocks_dependents(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    @flow.rule(A)
    def bad(c):
        raise ValueError("bug in plan")

    @flow.rule(B)
    def b(c):
        a = c.need(A)
        return lambda out: B(y=a.x)

    (_, ra), = flow.sweep(A)
    (_, rb), = flow.sweep(B)
    assert ra.status == "failed" and "bug in plan" in ra.reason
    assert rb.status == "blocked" and "needs a, whose plan failed: ValueError: bug in plan" in rb.reason


def test_every_context_method_sealed(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    @flow.config
    class P(Params):
        n: int = 1

    for i, use in enumerate([lambda c: c.files("*"), lambda c: c.peek("p.n"),
                             lambda c: c.values("p.n"), lambda c: c[P], lambda c: c.value(A)]):
        K = type(f"K{i}", (Artifact,), {"__annotations__": {"x": int}})

        def rule(c, K=K, use=use):
            def run(out):
                use(c)
                return K(x=1)
            return run
        flow.rule(K, name=f"k{i}")(rule)
        with pytest.raises(FlowError, match="used after plan returned"):
            flow.get(K)


def selection_flow(ordered):
    flow = Flow()

    @flow.config
    class Cpu(Group):
        pass

    class T(Cpu, default=True):
        pass

    class Pico(Cpu):
        pass

    class Rocket(Cpu):
        pass

    @flow.config
    class Base(Group):
        pass

    class B0(Base, default=True):
        pass

    class B1(Base):
        implies = {"cpu": "pico"}

    @flow.config
    class Top(Group):
        pass

    class T0(Top, default=True):
        pass

    class T1(Top):
        implies = {"base": "b1", "cpu": "rocket"} if ordered else {"cpu": "rocket"}

    return flow


def test_implied_selection_conflicts():
    s = selection_flow(ordered=True).schema()
    assert s.flatten(s.point({"top": "t1"})).sel["cpu"] == "rocket"   # more specific implier wins
    s = selection_flow(ordered=False).schema()
    with pytest.raises(ConfigError, match="conflicting implies for 'cpu': B1 sets 'pico', T1 sets 'rocket'"):
        s.flatten(s.point({"top": "t1", "base": "b1"}))
    assert s.flatten(s.point({"top": "t1", "base": "b1", "cpu": "t"})).sel["cpu"] == "t"  # explicit wins


def test_implies_unknown_variant_at_load():
    flow = Flow()

    @flow.config
    class Cpu(Group):
        pass

    class Pico(Cpu):
        pass

    class Fast(Cpu):
        implies = {"cpu": "pcio"}

    with pytest.raises(ConfigError, match="Fast.implies: unknown variant 'pcio' for group 'cpu'.*'pico'"):
        flow.schema()


def test_when_on_group_without_selection_errors(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    @flow.config
    class Board(Group):
        pass

    class Nexys(Board):
        pass

    @flow.rule(A, when=Nexys)
    def a(c):
        return lambda out: A(x=1)

    (_, r), = flow.sweep(A)
    assert r.status == "failed" and "no variant of 'board' selected" in r.reason
    assert flow.get(A, {"board": "nexys"}).x == 1


def test_meta_records_recipe_of_first_point(tmp_path):
    f = flow_with(tmp_path, v1)
    f.sweep(B, {"p.n": [1]})
    a = f.get(A)
    assert a.meta["point"] == {"p.n": 1} and a.meta["deps"] == []
    b = f.get(B, {"p.n": 1})
    assert b.meta["deps"] == [{"kind": "a", "id": a.meta["id"], "fp": a.meta["fp"]}]


def test_new_fields_are_absent_from_outdated_builds_and_fail_loudly(tmp_path, capsys):
    from pycrossflow import MissingField

    def make(with_size, reader, size_default=False):
        flow = Flow()
        flow.root = tmp_path

        class Lib(Artifact):
            path: str
        if with_size:
            Lib.__annotations__["size"] = int
            if size_default:
                Lib.size = -1

        class Use(Artifact):
            got: str

        if with_size:
            @flow.rule(Lib, name="lib")
            def lib(c):
                return lambda out: Lib(path="p", size=3)
        else:
            @flow.rule(Lib, name="lib")
            def lib(c):
                return lambda out: Lib(path="p")

        @flow.rule(Use, name="use", version=reader.__name__)
        def use(c):
            lib = c.need(Lib)
            return lambda out: Use(got=reader(lib))
        return flow, Use

    def path(lib):
        return lib.path

    def size(lib):
        return str(lib.size)

    def size_or_none(lib):
        return str(getattr(lib, "size", None))

    flow, Use = make(False, path)
    assert flow.get(Use).got == "p"
    # Lib gains a field: its old build is outdated, reused, and lacks it
    flow, Use = make(True, size)
    (_, r), = flow.sweep(Use)
    assert r.status == "failed" and "has no field 'size'" in r.reason
    err = capsys.readouterr().err
    assert "lib.size: this lib build" in err and "has no field 'size'" in err and err.split("(see ")[0].count("--rebuild lib") == 1
    assert "inputs built by older code, lacking fields lib.size:\n    xflow get lib --rebuild lib" in err
    assert "or renew everything outdated:\n    xflow get use --rebuild" in err
    flow, Use = make(True, size_or_none)                    # a dependent that can do without it
    assert flow.get(Use).got == "None"
    flow, Use = make(True, size, size_default=True)         # a declared default fills in
    assert flow.get(Use).got == "-1"
    flow, Use = make(True, size)
    assert flow.get(Use, renew=True).got == "3"             # renewed: the field is there
    assert issubclass(MissingField, AttributeError)
