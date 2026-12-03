"""v0.3 M3: actions, rules without an artifact."""
import re
import threading
from pathlib import Path

import pytest

from pycrossflow import FlowError, NotApplicable
from pycrossflow.cli import main
from conftest import make_project

EXAMPLE_ACTIONS = '''

ran = []

@flow.action
def show_cycles(c):
    """Print the cycles of the current point."""
    cyc = c.need(Cycles)
    def run(work):
        import threading
        (work / "note.txt").write_text("x")
        ran.append((cyc.cycles, threading.current_thread() is threading.main_thread(), work))
        print(f"cycles: {cyc.cycles}")
    return run

@flow.action(when=Fpga, name="program")
def program_board(c):
    bit = c.need(Bitstream)
    return lambda work: ran.append(("program", bit.bit))

@flow.action
def leak(c):
    sw = c[Sw]
    return lambda work: sw.bench

@flow.action
def broken(c):
    def run(work):
        raise RuntimeError("cable unplugged")
    return run
'''


@pytest.fixture
def actions(proj):
    flow, ns = proj
    g = {"flow": flow, **{k: getattr(ns, k) for k in vars(ns) if isinstance(getattr(ns, k), type)}}
    exec(EXAMPLE_ACTIONS, g)
    return flow, ns, g["ran"]


def test_do_builds_deps_then_runs_in_main_thread(actions, tmp_path):
    flow, ns, ran = actions
    flow.do("show_cycles", {"sw.bench": "dhry"})
    (cycles, main_thread, work), = ran
    assert main_thread and work == tmp_path / ".crossflow/work/show_cycles"
    assert cycles == flow.get(ns.Cycles, {"sw.bench": "dhry"}).cycles
    assert ns.calls["cycles"] == 1
    (work / "stale.txt").write_text("from last time")
    flow.do("show_cycles", {"sw.bench": "dhry"})            # runs again, rebuilds nothing
    assert len(ran) == 2 and ns.calls["cycles"] == 1
    assert not (work / "stale.txt").exists()                # work/ is emptied first


def test_dry_do_builds_nothing(actions):
    flow, ns, ran = actions
    plan = flow.do("program", dry=True)
    assert [n.kind._xf_kind for n in plan] == ["filelist", "bitstream"]
    assert all(n.action == "build" for n in plan) and ran == [] and sum(ns.calls.values()) == 0


def test_action_when_and_errors(actions):
    flow, ns, ran = actions
    with pytest.raises(NotApplicable, match="action program \\(when=Fpga\\) does not apply"):
        flow.do("program", {"target": "sky130"})
    with pytest.raises(FlowError, match=r"unknown action 'show_cycle' \(did you mean 'show_cycles'\?\)"):
        flow.do("show_cycle")
    with pytest.raises(FlowError, match="'cycles' is a kind, use `xflow get cycles`"):
        flow.do("cycles")
    with pytest.raises(FlowError, match="sealed|after plan returned"):
        flow.do("leak")


def test_actions_cannot_be_dependencies(actions):
    flow, ns, ran = actions

    class Bad(ns.Cycles.__base__):
        x: int

    @flow.rule(Bad)
    def bad(c):
        c.need("program")
        return lambda out: Bad(x=1)

    (_, r), = flow.sweep(Bad)
    assert r.status == "blocked" and "'program' is an action; actions can't be dependencies" in r.reason


def test_cli_do(actions, tmp_path, capsys, monkeypatch):
    flow, ns, ran = actions
    monkeypatch.setattr("pycrossflow.cli.load", lambda path=None: flow)
    assert main(["do", "show_cycles", "sw.bench=coremark"]) == 0
    out, err = capsys.readouterr()
    assert "cycles: " in out and "summary: 4 built" in err      # the action keeps stdout
    assert main(["do", "show_cycles", "sw.bench=*"]) == 2
    assert "an action takes one point, got 2 (swept: sw.bench)" in capsys.readouterr().err
    assert main(["do", "program", "--dry"]) == 0
    out = capsys.readouterr().out
    assert "bitstream" in out and "missing -> build" in out
    assert main(["do", "program", "target=sky130"]) == 1
    assert "n/a: action program (when=Fpga) does not apply" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="cable unplugged"):
        main(["do", "broken"])                                  # traceback, exit code 1
    assert main(["ls"]) == 0
    out = capsys.readouterr().out
    assert "\nactions\n" in out and re.search(r"\n    show_cycles  +Print the cycles", out) and re.search(r"\n    program  +Fpga", out)
    assert (tmp_path / ".crossflow/work/show_cycles").exists()
    assert main(["gc"]) == 0 and not (tmp_path / ".crossflow/work").exists()
