"""M5: assignment parsing, CLI commands and the Python API, end to end on the example."""
import json
import re
import shutil
from pathlib import Path

import pytest

import pycrossflow
from pycrossflow import Axis, ConfigError, Flow, Group, Params
from pycrossflow.cli import main, parse_assignments

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/cpu_sweep"
FIRST = ["get", "cycles", "cpu=turvo32,picorv32", "cpu.icache=1024,4096", "sw.bench=*",
         "exec=verilator,iss"]


# ---- parsing ---------------------------------------------------------------------

@pytest.fixture
def schema():
    flow = Flow()

    @flow.config
    class Cpu(Group):
        icache: int = 4096

    class T(Cpu, default=True):
        pass

    class P(Cpu, name="pico"):
        pass

    @flow.config
    class Opt(Params):
        name: str = "x"
        ratio: float = 1.0
        on: bool = False
        tags: list[str] = []
        env: dict[str, int] = {}
        limit: int | None = None
        level: int = Axis(1, [1, 2, 3])

        @property
        def label(self) -> str:
            return self.name

    return flow.schema()


def test_parse_scalars_and_sweeps(schema):
    spec = parse_assignments(schema, ["cpu=t,pico", "cpu.icache=1024,2048", "opt.name=a b",
                                      "opt.ratio=0.5", "opt.on=yes", "opt.limit=7"])
    assert spec == {"cpu": ["t", "pico"], "cpu.icache": [1024, 2048], "opt.name": ["a b"],
                    "opt.ratio": [0.5], "opt.on": [True], "opt.limit": [7]}
    assert parse_assignments(schema, ["opt.name=a,b"]) == {"opt.name": ["a", "b"]}
    assert parse_assignments(schema, ["opt.on=0,true"]) == {"opt.on": [False, True]}


def test_parse_containers_never_split(schema):
    spec = parse_assignments(schema, ['opt.tags=["a,b","c"]', 'opt.env={"A":1,"B":2}'])
    assert spec == {"opt.tags": ["a,b", "c"], "opt.env": {"A": 1, "B": 2}}


def test_parse_star_and_literal(schema):
    assert parse_assignments(schema, ["cpu=*", "opt.level=*"]) == {"cpu": "*", "opt.level": "*"}
    spec = parse_assignments(schema, ['opt.name:="a,b"', "opt.limit:=null", "opt.level:=2",
                                      'opt.tags:=["x"]'])
    assert spec == {"opt.name": ["a,b"], "opt.limit": [None], "opt.level": [2], "opt.tags": ["x"]}


def test_parse_errors(schema):
    with pytest.raises(ConfigError, match="cpu.icache: cannot parse 'big' as int"):
        parse_assignments(schema, ["cpu.icache=big"])
    with pytest.raises(ConfigError, match="opt.on: cannot parse 'maybe' as bool"):
        parse_assignments(schema, ["opt.on=maybe"])
    with pytest.raises(ConfigError, match="opt.tags: cannot parse"):
        parse_assignments(schema, ["opt.tags=a,b"])
    with pytest.raises(ConfigError, match=r"unknown key 'cpu.icahce' \(did you mean 'cpu.icache'\?\)"):
        parse_assignments(schema, ["cpu.icahce=2048"])
    with pytest.raises(ConfigError, match="derived value"):
        parse_assignments(schema, ["opt.label=x"])
    with pytest.raises(ConfigError, match="expected KEY=VALUE"):
        parse_assignments(schema, ["cpu"])
    with pytest.raises(ConfigError, match="assigned twice"):
        parse_assignments(schema, ["cpu=t", "cpu=pico"])
    with pytest.raises(ConfigError, match="invalid JSON"):
        parse_assignments(schema, ["opt.level:=[1"])


def test_expand_cartesian_and_validates_every_point(schema):
    flow = Flow()
    flow._schema = schema
    pts, swept = flow.expand(parse_assignments(schema, ["cpu=*", "opt.level=1,2", "opt.name=z"]))
    assert len(pts) == 4 and swept == ["cpu", "opt.level"]
    with pytest.raises(ConfigError, match="opt.level must be int"):
        flow.expand({"opt.level": [1, "two"]})
    with pytest.raises(ConfigError, match="has no domain"):
        flow.expand({"opt.name": "*"})


# ---- end to end on the example ------------------------------------------------------

@pytest.fixture
def example(tmp_path, monkeypatch):
    d = tmp_path / "cpu_sweep"
    shutil.copytree(EXAMPLE, d, ignore=shutil.ignore_patterns("build", "results", "__pycache__"))
    monkeypatch.chdir(d)
    log = tmp_path / "stub.log"
    monkeypatch.setenv("STUB_LOG", str(log))
    calls = lambda tool: sum(1 for l in log.read_text().splitlines() if l.startswith(tool)) \
        if log.exists() else 0
    return d, calls, log


def test_first_command_end_to_end(example, capsys):
    d, calls, log = example
    assert main(FIRST) == 0
    out, err = capsys.readouterr()
    rows = out.strip().splitlines()
    assert rows[0].split() == ["cpu", "cpu.icache", "sw.bench", "exec", "status", "path"]
    assert len(rows) == 1 + 2 * 2 * 3 * 2 and all(" built " in r for r in rows[1:])
    assert calls("gcc") == 3            # each Elf once per benchmark
    assert calls("verilator") == 4      # one Verilator Simulator per (cpu, icache)
    assert calls("spike") == 3          # iss Cycles shared by every cpu/icache row
    assert "summary: 27 built" in err
    log.unlink()
    assert main(FIRST) == 0             # second invocation does no work
    out, err = capsys.readouterr()
    assert not log.exists() and "summary: 0 built, 27 fresh" in err
    assert all(" fresh " in r for r in out.strip().splitlines()[1:])


def test_typo_fails_before_any_build(example, capsys):
    d, calls, log = example
    assert main(["get", "cycles", "cpu.icahce=2048"]) == 2
    err = capsys.readouterr().err
    assert "unknown key 'cpu.icahce'" in err and "did you mean 'cpu.icache'" in err
    assert not (d / "build").exists() and not log.exists()
    assert main(["get", "cylces"]) == 2
    assert "did you mean 'cycles'" in capsys.readouterr().err
    assert main(["get", "cycles", "target=sky130", "target.part=x"]) == 2
    assert "not a field of variant 'sky130'" in capsys.readouterr().err


def test_sweep_with_one_bad_point_fails_up_front(example, capsys):
    d, calls, log = example
    assert main(["get", "cycles", "target=nexys_video,sky130", "target.part=xc7"]) == 2
    assert "'target.part' is not a field of variant 'sky130'" in capsys.readouterr().err
    assert not log.exists()


def test_dry_json_link_show_ls_gc(example, capsys):
    d, calls, log = example
    assert main(["get", "cycles", "sw.bench=coremark,median", "--dry"]) == 0
    out = capsys.readouterr().out
    assert "missing -> build" in out and "elf" in out and not log.exists()
    assert main(["get", "cycles", "sw.bench=coremark,median", "--json", "--link", "res"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["status"] for r in rows] == ["built", "built"] and rows[0]["fields"]["cycles"] > 0
    assert (d / "res/sw.bench=coremark").resolve() == Path(rows[0]["path"])
    assert main(["show", "cycles", "sw.bench=coremark"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"status\s+fresh -> use", out) and re.search(r"cycles\s+\d+", out) and "elf " in out and "filelist" in out
    assert main(["ls"]) == 0
    out = capsys.readouterr().out
    assert "picorv32" in out and re.search(r"sw\.bench\s+str\s+'coremark'\s+\['coremark', 'dhrystone', 'median'\]", out)
    assert main(["gc"]) == 0
    assert "gc: kept" in capsys.readouterr().out


def test_link_with_slash_and_no_swept_keys(example, capsys):
    d, calls, log = example
    assert main(["get", "icache_sweep", "sweep.icache=[1024,2048]", "--link", "results"]) == 0
    assert (d / "results/icache_sweep/sweep.csv").read_text().startswith("icache,bench,cycles\n1024,")
    assert main(["get", "elf", "sw.flags=-O2,-O3 -g/x", "--link", "results"]) == 0
    assert sorted(p.name for p in (d / "results").iterdir()) == \
        ["icache_sweep", "sw.flags=-O2", "sw.flags=-O3 -g_x"]


def test_closure_and_na_rows(example, capsys):
    d, calls, log = example
    assert main(["get", "closed_bitstream", "target=nexys_video,sky130", "impl.directive=Explore"]) == 0
    out = capsys.readouterr().out
    assert "n/a" in out and "built" in out
    assert calls("vivado") == 2         # seeds 0 and 1 (timing met with Explore at seed 1)
    assert main(["get", "closed_bitstream", "--force", "bitstrem"]) == 2
    assert "did you mean 'bitstream'" in capsys.readouterr().err


def test_force_and_stale_flags(example, capsys):
    d, calls, log = example
    assert main(["get", "bitstream"]) == 0
    (d / "rtl/turvo32/alu.sv").write_text("module turvo32_alu; wire w; endmodule\n")
    assert main(["get", "bitstream"]) == 0
    out, err = capsys.readouterr()
    assert calls("vivado") == 1 and "reusing stale bitstream" in err and "reused" in out
    assert main(["get", "bitstream", "--stale", "rebuild"]) == 0
    assert calls("vivado") == 2
    assert main(["get", "bitstream", "--force", "bitstream", "-j", "2"]) == 0
    assert calls("vivado") == 3


def test_failure_exit_code(example, capsys):
    d, calls, log = example
    (d / "tools/spike").write_text("#!/bin/sh\nexit 1\n")
    assert main(["get", "cycles", "exec=iss"]) == 1
    err = capsys.readouterr().err
    assert "failed" in err and (d / "build/failed").exists()


def test_python_api(example):
    d, calls, log = example
    flow = pycrossflow.load()
    ns = __import__("crossflow")
    r = flow.get(ns.Cycles, {"cpu": ns.PicoRV32, "sw.bench": "coremark"})
    assert isinstance(r, ns.Cycles) and r.cycles > 0
    rows = flow.sweep(ns.Cycles, {"sw.bench": "*", "cpu.icache": [1024, 2048]})
    assert len(rows) == 6 and all(isinstance(x, ns.Cycles) for _, x in rows)
    assert rows[0][0].sets == {"cpu.icache": 1024, "sw.bench": "coremark"}
    nodes = flow.plan("cycles", {"sw.bench": "median"})
    assert {n.kind._xf_kind for n in nodes} == {"filelist", "elf", "simulator", "cycles"}
    assert {n.status for n in nodes} == {"missing", "fresh"} and calls("gcc") == 3
    (_, o), = flow.sweep("closed_bitstream", {"target": "sky130"})
    assert o.status == "n/a" and "when=Fpga" in o.reason
    with pytest.raises(pycrossflow.NotApplicable):
        flow.get("closed_bitstream", {"target": "sky130"})
    assert pycrossflow.load(d / "crossflow.py").root == d


def test_describe_and_ls_json(example, capsys):
    d, calls, log = example
    flow = pycrossflow.load()
    desc = flow.describe()
    assert json.loads(json.dumps(desc)) == desc                       # JSON-compatible
    s = flow.schema()
    assert set(desc["groups"]) == set(s.groups) and set(desc["params"]) == set(s.params)
    assert desc["groups"]["cpu"]["fields"] == {"top": "str", "rtl": "str", "icache": "int"}
    assert desc["groups"]["cpu"]["variants"]["picorv32"]["values"]["icache"] == 0
    assert desc["params"]["sw"]["fields"]["bench"]["domain"] == ["coremark", "dhrystone", "median"]
    assert desc["derived"] == ["tools.vivado_bin"]
    assert set(desc["kinds"]) == set(flow.kinds) and len(desc["rules"]) == len(flow.rules)
    implement = next(r for r in desc["rules"] if r["name"] == "implement")
    assert implement == {"name": "implement", "module": "crossflow", "doc": "", "when": ["Fpga"],
                         "kind": "bitstream", "sticky": True, "resources": {"cpu": 8, "vivado": 1}}
    assert main(["ls", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == desc


def test_show_shortens_long_values_and_queries_them(example, capsys, monkeypatch):
    d, calls, log = example
    main(["get", "cycles", "sw.bench=coremark"])
    many = [f"rtl/turvo32/gen{i}.sv" for i in range(20)]   # more input files than show lists
    for f in many:
        (d / f).write_text("module x; endmodule\n")
    main(["get", "filelist"])
    capsys.readouterr()
    assert main(["show", "filelist"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"files\s+22\n", out) and "gen3.sv" not in out              # counted, not listed
    assert re.search(r"files\s+\[22 entries: rtl/turvo32/alu.sv, …\]", out)       # the field, in brief
    assert "shortened: files, fields.files. One in full: xflow show filelist --part files; all: -v" in out
    assert main(["show", "filelist", "-v"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"\n    [0-9a-f]{20}  rtl/turvo32/alu.sv\n", out)            # hash before the name
    assert "gen19.sv" in out and "shortened" not in out
    assert main(["show", "filelist", "--part", "fields.files"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 22 and lines[0] == "rtl/turvo32/alu.sv"                  # one per line, in full
    assert main(["show", "filelist", "--part", "reads.cpu.icache"]) == 0
    assert capsys.readouterr().out == "4096\n"
    assert main(["show", "filelist", "--part", "files", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["files"]) == 22
    assert main(["show", "filelist", "--part", "fields.flies"]) == 2
    assert "did you mean 'files'" in capsys.readouterr().err
    assert main(["show", "filelist", "--part", "dpes"]) == 2
    assert "did you mean 'deps'" in capsys.readouterr().err


def test_ls_is_aligned_tables(example, capsys):
    assert main(["ls"]) == 0
    out = capsys.readouterr().out
    rules = out[out.index("\nrules\n"):out.index("\nresources")].splitlines()
    second = {re.match(r"    \S+\s+", r).end() for r in rules if r.startswith("    ")}   # where column 2 starts
    assert len(second) == 1 and re.search(r"implement\s+bitstream\s+Fpga\s+sticky", out)
    assert re.search(r"\n  cpu\n    variant\s+top\s+rtl\s+icache\n", out)       # a group with fields: a table
    assert re.search(r"\n  exec  verilator \(default\), iss\n", out)            # without: a line
    assert "\x1b[" not in out                                                     # no styles in a pipe


def test_terminal_styles_and_widths(monkeypatch, capsys):
    from pycrossflow import term
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("CLICOLOR_FORCE", raising=False)
    assert term.style("x", "label") == "x" and term.head("groups") == "groups"   # not a terminal
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert term.style("x", "label") == "\x1b[1mx\x1b[0m" and term.style("", "label") == ""
    assert term.style("x", "value") == "\x1b[36mx\x1b[0m"
    assert "\x1b[32mfresh" in term.status("fresh -> use")
    # section headers: never the highlight colour; XFLOW_HEADERS picks one of four styles
    monkeypatch.delenv("XFLOW_HEADERS", raising=False)
    assert term.head("  groups") == "  \x1b[1;35mgroups\x1b[0m"                  # magenta by default
    for name, want in (("underline", "\x1b[1;4mgroups"), ("bar", "\x1b[1;7m groups "), ("caps", "\x1b[1mGROUPS")):
        monkeypatch.setenv("XFLOW_HEADERS", name)
        assert term.head("groups").startswith(want) and "36m" not in term.head("groups")
    monkeypatch.setenv("NO_COLOR", "1")
    assert term.style("x", "label") == "x"
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("COLUMNS", "40")
    t = term.table([["a" * 30, "b" * 30, "c" * 30]], header=["one", "two", "three"])
    plain = re.sub(r"\x1b\[[0-9;]*m", "", t)
    assert all(len(line) <= 40 for line in plain.splitlines()) and "…" in plain
    assert term.brief(list(range(100)))[0] == "[100 entries: 0, …]" and term.brief([1, 2]) == ("[1, 2]", False)
    assert term.brief({str(i): i for i in range(40)})[0] == "{40 keys: '0', '1', '2', …}"


def test_ls_stored_lists_artifacts_by_kind_fresh_or_stale(example, capsys):
    d, calls, log = example
    assert main(["ls", "--stored"]) == 0 and "nothing stored" in capsys.readouterr().out
    main(["get", "cycles", "sw.bench=coremark,median,dhrystone", "cpu=turvo32,picorv32"])
    (d / "sw/bench/median.c").write_text((d / "sw/bench/median.c").read_text() + "// edited\n")
    store = d / "build/store"   # an entry whose kind the flow no longer has: an orphan
    some = next(p for p in sorted(store.iterdir()) if json.loads((p / (p / "latest").read_text() / "meta.json").read_text())["kind"] == "elf")
    gone = store / "0000000000orphan0000"
    shutil.copytree(some, gone)
    meta = gone / (gone / "latest").read_text() / "meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), "kind": "old_kind", "id": gone.name}))
    capsys.readouterr()

    assert main(["ls", "--stored"]) == 0
    out = capsys.readouterr().out
    cyc = out[out.index("cycles  6 stored"):].split("\n\n")[0].splitlines()
    assert cyc[0] == "cycles  6 stored: 4 fresh, 2 stale"
    assert cyc[1].split() == ["cpu", "sw.bench", "status", "built", "id"]
    assert [r.split()[:3] for r in cyc[2:]] == [["picorv32", "coremark", "fresh"], ["picorv32", "dhrystone", "fresh"],
                                                ["picorv32", "median", "stale"], ["turvo32", "coremark", "fresh"],
                                                ["turvo32", "dhrystone", "fresh"], ["turvo32", "median", "stale"]]
    assert re.search(r"old_kind  1 stored: 1 orphan\n.*\n.*orphan .*unknown kind 'old_kind'", out)
    assert out.rstrip().endswith("all  14 stored: 10 fresh, 3 stale, 1 orphan")
    assert main(["ls", "--stored", "cycles", "--status", "stale"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("cycles  2 stored: 2 stale") and "fresh" not in out and "elf" not in out
    assert main(["ls", "--stored", "--status", "stale,orphan", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert sorted(r["status"] for r in rows) == ["orphan", "stale", "stale", "stale"]   # median's elf too
    assert all(Path(r["entry"]).is_dir() and r["built"] for r in rows)
    assert main(["ls", "--stored", "--status", "stal"]) == 2 and "did you mean 'stale'" in capsys.readouterr().err
    assert main(["ls", "cycles"]) == 2 and "add --stored" in capsys.readouterr().err
    assert main(["ls", "--stored", "cylces"]) == 2 and "did you mean 'cycles'" in capsys.readouterr().err
    assert main(["ls", "--stored", "old_kind"]) == 0                          # a kind only the store has
    assert capsys.readouterr().out.startswith("old_kind  1 stored: 1 orphan")


def test_show_explorer_opens_the_store_folder(example, capsys, monkeypatch):
    import pycrossflow.cli as cli
    d, calls, log = example
    opened = []
    monkeypatch.setattr(cli, "open_folder", lambda path: opened.append(path))
    assert main(["show", "cycles", "sw.bench=coremark", "--explorer"]) == 1
    assert "not built yet; build it with: xflow get cycles sw.bench=coremark" in capsys.readouterr().err and not opened
    main(["get", "cycles", "sw.bench=coremark,median"])
    capsys.readouterr()
    assert main(["show", "cycles", "sw.bench=coremark", "--explorer"]) == 0
    (path,) = opened
    assert path.parent.parent.name == "store" and (path / "result.json").exists()
    assert "opened build/store/" in capsys.readouterr().out
    (d / "sw/bench/median.c").write_text("// edited\n")             # stale: its latest build opens
    assert main(["show", "cycles", "sw.bench=median", "--explorer"]) == 0
    assert opened[-1].name == (opened[-1].parent / "latest").read_text() and "stale" in capsys.readouterr().out
    assert main(["show", "cycles", "sw.bench=*", "--explorer"]) == 1      # dhrystone isn't built
    assert len(opened) == 4 and "dhrystone: not built yet" in capsys.readouterr().err
    monkeypatch.setattr(cli, "EXPLORER_MAX", 1)
    assert main(["show", "cycles", "sw.bench=coremark,median", "--explorer"]) == 2
    assert "opens at most 1: narrow the point" in capsys.readouterr().err
    assert main(["show", "cycles", "--explorer", "--json"]) == 2


def test_open_folder_uses_the_platform_opener(tmp_path, monkeypatch):
    import pycrossflow.cli as cli
    from pycrossflow import FlowError
    ran = []
    monkeypatch.setattr(cli.subprocess, "Popen", lambda cmd, **kw: ran.append((cmd, kw["start_new_session"])))
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    cli.open_folder(tmp_path)
    assert ran[-1] == (["open", str(tmp_path)], True)                    # detached, not waited for
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(cli.shutil, "which", lambda c: f"/usr/bin/{c}" if c in ("gio", "xdg-open") else None)
    cli.open_folder(tmp_path)
    assert ran[-1][0] == ["xdg-open", str(tmp_path)]
    monkeypatch.setattr(cli.shutil, "which", lambda c: None)
    with pytest.raises(FlowError, match="install xdg-utils"):
        cli.open_folder(tmp_path)
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(cli.os, "uname", lambda: type("U", (), {"release": "6.1-generic"})())
    with pytest.raises(FlowError, match="no graphical session"):
        cli.open_folder(tmp_path)


def test_outdated_builds_reused_and_renewed(example, capsys):
    d, calls, log = example
    main(["get", "cycles", "sw.bench=coremark"])
    main(["get", "elf", "sw.bench=median"])      # an elf with no cycles built from it yet
    src = (d / "crossflow.py").read_text()
    (d / "crossflow.py").write_text(src.replace("    isa, flags, bench = sw.isa, sw.flags, sw.bench\n",
                                                "    isa, flags, bench = sw.isa, sw.flags, sw.bench\n    unused = 0\n", 1))
    capsys.readouterr()
    assert main(["get", "cycles", "sw.bench=coremark", "--dry"]) == 0
    assert re.search(r"elf\s+\S+\s+outdated -> reuse", capsys.readouterr().out)
    gcc = calls("gcc")
    assert main(["get", "cycles", "sw.bench=coremark"]) == 0
    out, err = capsys.readouterr()
    assert calls("gcc") == gcc and "1 outdated" in err and "reused 1 outdated build (elf " in err
    assert main(["ls", "--stored", "elf", "--status", "outdated"]) == 0
    assert capsys.readouterr().out.startswith("elf  2 stored: 2 outdated")
    assert main(["get", "cycles", "--rebuild", "sw.bench=coremark"]) == 0   # an assignment, not a kind
    out, err = capsys.readouterr()
    assert calls("gcc") == gcc + 1 and "summary: 2 built" in err             # elf, then cycles from it
    assert main(["get", "cycles", "sw.bench=coremark", "--rebuild", "elf"]) == 0   # a kind: even when fresh
    assert calls("gcc") == gcc + 2
    assert main(["get", "cycles", "sw.bench=coremark", "--force", "elf"]) == 0     # before 0.5, still works
    assert calls("gcc") == gcc + 3

    # Elf gains a field: the stored elf lacks it; show says so, a dependent reading it fails loudly
    src = (d / "crossflow.py").read_text()
    src = src.replace("class Elf(Artifact):\n    elf: Path\n", "class Elf(Artifact):\n    elf: Path\n    size: int\n", 1)
    src = src.replace('return Elf(elf=out / "prog.elf")', 'return Elf(elf=out / "prog.elf", size=1)', 1)
    src = src.replace("log = sh(sim.command(elf.elf), capture=True)", "log = sh(sim.command(elf.elf), capture=True) + str(elf.size)", 1)
    (d / "crossflow.py").write_text(src)
    capsys.readouterr()
    assert main(["show", "elf", "sw.bench=coremark"]) == 0
    assert re.search(r"size\s+not in this build", capsys.readouterr().out)
    assert main(["get", "cycles", "sw.bench=coremark"]) == 0      # cycles is outdated too: reused, not run
    assert main(["get", "cycles", "sw.bench=median"]) == 1        # it runs, and its elf lacks size
    err = capsys.readouterr().err
    assert "elf.size: this elf build" in err and "xflow get elf sw.bench=median --rebuild elf" in err
    assert "xflow get cycles sw.bench=median --rebuild" in err
    assert main(["get", "cycles", "sw.bench=median", "--rebuild"]) == 0
