"""Results that hold wherever the project and the store are: store-relative fields, `rel()`, the
variables tools get, and `xflow check` (SPEC 4.4, 6, 8.2)."""
import gzip
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import pycrossflow
from pycrossflow import Artifact, Flow, FlowError, logged, rel, sh
from pycrossflow.cli import main

PROJECT = '''
import os
from pathlib import Path
from pycrossflow import Artifact, Flow, rel, sh
flow = Flow()
HERE = Path(__file__).parent

class Syn(Artifact):
    netlist: Path

class Impl(Artifact):
    netlist: Path         # in syn's entry
    flist: Path
    env: Path
    seen: str             # what a tool found by following flist and env

@flow.rule(Syn)
def syn(c):
    def run(out):
        (out / "top.v").write_text("module top; endmodule\\n")
        return Syn(netlist=out / "top.v")
    return run

@flow.rule(Impl)
def impl(c):
    s, src = c.need(Syn), c.files("rtl/*.sv")
    def run(out):
        (out / "sim").mkdir()
        (out / "files.f").write_text("".join(rel(p, out / "sim") + "\\n" for p in [s.netlist, *src]))
        (out / "env.f").write_text(f"$XFLOW_STORE/{rel(s.netlist, out.parents[1])}\\n$XFLOW_ROOT/rtl/x.sv\\n")
        sh(["sh", "-c", "cat $(cat ../files.f) >seen; eval cat $(cat ../env.f) >>seen"], cwd=out / "sim")
        return Impl(netlist=s.netlist, flist=out / "files.f", env=out / "env.f", seen=(out / "sim/seen").read_text())
    return run
'''
SEEN = "module top; endmodule\nmodule x; endmodule\n" * 2


def project(d: Path) -> Path:
    (d / "rtl").mkdir(parents=True)
    (d / "rtl/x.sv").write_text("module x; endmodule\n")
    (d / "crossflow.py").write_text(PROJECT)
    return d


def read_list(impl) -> list[str]:
    return [(impl.out / "sim" / p).read_text() for p in impl.flist.read_text().split()]


# ---- a result used at another path --------------------------------------------------------

def test_results_hold_after_moving_the_project(tmp_path):
    a = pycrossflow.load(project(tmp_path / "a/soc") / "crossflow.py").get("impl")
    assert a.seen == SEEN
    shutil.move(tmp_path / "a/soc", tmp_path / "elsewhere")
    flow = pycrossflow.load(tmp_path / "elsewhere/crossflow.py")
    assert [n.action for n in flow.plan("impl")] == ["use", "use"]
    b = flow.get("impl")
    assert b.netlist.is_relative_to(tmp_path / "elsewhere") and b.netlist.read_text().startswith("module top")
    assert read_list(b) == ["module top; endmodule\n", "module x; endmodule\n"]


def test_a_field_into_another_entry_holds_for_a_store_outside_the_project(tmp_path, monkeypatch):
    monkeypatch.setenv("CROSSFLOW_STORE", str(tmp_path / "store1"))
    f = project(tmp_path / "soc") / "crossflow.py"
    a = pycrossflow.load(f).get("impl")
    s = json.loads((a.out / "result.json").read_text())["fields"]["netlist"]
    assert s == "store:" + "/".join(a.netlist.parts[-3:])          # was abs:/... before 1.2
    shutil.move(tmp_path / "store1", tmp_path / "store2")
    monkeypatch.setenv("CROSSFLOW_STORE", str(tmp_path / "store2"))
    b = pycrossflow.load(f).get("impl")
    assert b.netlist.is_relative_to(tmp_path / "store2") and b.netlist.exists()


def test_fields_stored_before_1_2_are_read(tmp_path):
    f = project(tmp_path / "soc") / "crossflow.py"
    a = pycrossflow.load(f).get("impl")
    r = a.out / "result.json"
    r.write_text(r.read_text().replace('"store:', '"root:build/store/'))
    assert "root:build/store/" in r.read_text() and pycrossflow.load(f).get("impl").netlist == a.netlist


# ---- rel() --------------------------------------------------------------------------------

def in_job(root: Path, fn):
    """What `fn(out)` returns inside a build."""
    flow, got = Flow(), []
    flow.root = root

    class R(Artifact):
        n: int

    @flow.rule(R)
    def r(c):
        def run(out):
            got.append(fn(out))
            return R(n=0)
        return run
    flow.get(R, force=[R])
    return got[0]


def test_rel(tmp_path):
    assert in_job(tmp_path, lambda out: rel(out / "a/b.v")) == "a/b.v"
    assert in_job(tmp_path, lambda out: rel(tmp_path / "rtl/x.sv")) == "../../../../rtl/x.sv"
    assert in_job(tmp_path, lambda out: rel(tmp_path / "rtl/x.sv", start=tmp_path)) == "rtl/x.sv"
    assert in_job(tmp_path, lambda out: rel(str(out), start=str(out / "sim"))) == ".."
    for p in ("/nix/store/abc-asap7/x.lib", "/opt/x/../y"):         # elsewhere: as given
        assert in_job(tmp_path, lambda out: rel(p)) == p
    with pytest.raises(FlowError, match="absolute paths, got 'rtl/x.sv'"):
        in_job(tmp_path, lambda out: rel("rtl/x.sv"))
    with pytest.raises(FlowError, match="absolute paths, got 'sim'"):
        in_job(tmp_path, lambda out: rel(out, "sim"))
    with pytest.raises(FlowError, match="running build or action"):
        rel(tmp_path)


def test_rel_of_a_project_reached_through_a_symlink(tmp_path):
    (tmp_path / "disk/soc/rtl").mkdir(parents=True)
    (tmp_path / "disk/soc/rtl/x.sv").write_text("x")
    (tmp_path / "ip").mkdir()
    (tmp_path / "ip/y.sv").write_text("y")
    (tmp_path / "disk/soc/ip").symlink_to(tmp_path / "ip")          # inside the project, whatever it links to
    (tmp_path / "soc").symlink_to(tmp_path / "disk/soc")

    def fn(out):
        ps = [rel(tmp_path / "soc/rtl/x.sv"), rel(tmp_path / "disk/soc/ip/y.sv")]
        return ps, [(out / p).read_text() for p in ps]
    assert in_job(tmp_path / "soc", fn) == (["../../../../rtl/x.sv", "../../../../ip/y.sv"], ["x", "y"])


# ---- XFLOW_ROOT and XFLOW_STORE -----------------------------------------------------------

VARS = ["sh", "-c", "echo $XFLOW_ROOT $XFLOW_STORE $MORE"]


def test_tools_get_the_directories(tmp_path, monkeypatch):
    monkeypatch.setenv("XFLOW_ROOT", "/of/an/outer/xflow")
    here = f"{tmp_path} {tmp_path}/build/store"
    assert in_job(tmp_path, lambda out: sh(VARS, capture=True)).strip() == here
    assert in_job(tmp_path, lambda out: sh(VARS, env={"MORE": "1"}, capture=True)).strip() == f"{here} 1"
    assert in_job(tmp_path, lambda out: sh(VARS, env={"XFLOW_ROOT": "mine"}, capture=True)).startswith("mine ")
    log = in_job(tmp_path, lambda out: (subprocess.run(logged(VARS), check=True), out / "crossflow.log")[1])
    assert log.read_text().strip() == here
    assert sh(VARS, capture=True).strip() == "/of/an/outer/xflow"    # outside a job: nothing is set


def test_actions_get_them_too(tmp_path):
    flow = Flow()
    flow.root = tmp_path

    @flow.action
    def look(c):
        return lambda work: (rel(work / "x"), sh(VARS, capture=True).strip(),
                             subprocess.run(logged(VARS), capture_output=True, text=True).stdout.strip())
    here = f"{tmp_path} {tmp_path}/build/store"
    assert flow.do("look") == ("x", here, here)
    with pytest.raises(FlowError, match="running build or action"):
        rel(tmp_path)


# ---- xflow check --------------------------------------------------------------------------

CHECKED = '''
import gzip, os
from pathlib import Path
from pycrossflow import Artifact, Flow, sh
flow = Flow()
ROOT = Path(__file__).resolve().parent

class Clean(Artifact):
    f: Path
    src: Path
    pdk: Path
    text: str

class Bad(Artifact):
    cmd: list[str]
    opt: dict[str, Path]
    d: Path

@flow.rule(Clean)
def clean(c):
    def run(out):
        sh(["echo", ROOT])                                  # the log isn't part of the result
        (out / "report.txt").write_text(f"made in {out}")   # nor is what no field points to
        (out / "f").write_text(f"../x /elsewhere {ROOT}2/x {ROOT}.old/y </root>")
        return Clean(f=out / "f", src=ROOT / "crossflow.py", pdk=Path("/nix/store/abc-pdk/x.lib"), text="a/b")
    return run

@flow.rule(Bad)
def bad(c):
    def run(out):
        d = out / "d"
        (d / "sub").mkdir(parents=True)
        (d / "list.f").write_text(f"a.sv\\n-I{ROOT}/rtl \\"{out}/x y\\"\\n")
        (d / "sub/prog").write_bytes(b"\\x7fELF\\0\\0" + os.fsencode(ROOT / "main.c") + b"\\0")
        (d / "home.txt").write_text(os.path.expanduser("~/pdk/x.lib"))
        (d / "link").symlink_to(ROOT / "rtl")
        (d / "ok").symlink_to("list.f")
        (d / "empty").touch()
        with gzip.open(d / "wave.gz", "wb") as f:
            f.write(b"x")
        return Bad(cmd=[f"{out}/sim", "+x", f"--y={ROOT}"], opt={"lib": Path("/opt/lib.a")}, d=d)
    return run
'''


def test_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", "/home/someone")
    (tmp_path / "crossflow.py").write_text(CHECKED)
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 0 and "0 results checked: no absolute paths" in capsys.readouterr().out
    main(["get", "clean"])
    capsys.readouterr()
    assert main(["check"]) == 0 and capsys.readouterr().out == "1 result checked: no absolute paths\n"
    main(["get", "bad"])
    capsys.readouterr()
    assert main(["check", "--json"]) == 1
    (r,) = json.loads(capsys.readouterr().out)
    assert r["kind"] == "bad" and r["unsearched"] == ["d/wave.gz"]
    out = Path(r["path"])
    assert {f["where"]: (f["path"], f["count"]) for f in r["found"]} == {
        "field cmd": (f"{out}/sim", 2), "field opt": ("/opt/lib.a", 1),
        "d/list.f (line 2)": (f"{tmp_path}/rtl", 2), "d/sub/prog (binary)": (f"{tmp_path}/main.c", 1),
        "d/home.txt (line 1)": ("/home/someone/pdk/x.lib", 1), "d/link (symlink)": (f"{tmp_path}/rtl", 1)}
    assert main(["check"]) == 1
    text = capsys.readouterr().out
    assert text.startswith("bad  defaults") and "2 results checked: 1 with absolute paths; 1 compressed file not" in text
    assert main(["check", "clean"]) == 0
    assert main(["check", "claen"]) == 2 and "did you mean 'clean'" in capsys.readouterr().err


def test_the_example_can_move(tmp_path, monkeypatch, capsys):
    """Every kind of the example is free of absolute paths, and its simulator runs elsewhere."""
    src = Path(__file__).resolve().parents[1] / "examples/cpu_sweep"
    shutil.copytree(src, tmp_path / "a", ignore=shutil.ignore_patterns("build", "__pycache__", ".mypy_cache"))
    monkeypatch.chdir(tmp_path / "a")
    for a in (["get", "icache_sweep"], ["get", "closed_bitstream"], ["get", "cycles", "exec=iss"]):
        assert main(a) == 0
    capsys.readouterr()
    assert main(["check"]) == 0, capsys.readouterr().out
    monkeypatch.chdir(tmp_path)
    shutil.move(tmp_path / "a", tmp_path / "b")
    flow = pycrossflow.load(tmp_path / "b/crossflow.py")
    sim, elf = flow.get("simulator"), flow.get("elf")
    assert "cycles=" in subprocess.run(sim.command(elf.elf), capture_output=True, text=True, check=True).stdout
