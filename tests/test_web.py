"""The optional web UI's backend (pycrossflow.web): state, commands, jobs, logs, HTTP."""
import gzip
import json
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import pycrossflow
from pycrossflow import FlowError
from pycrossflow.web import App, server

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/cpu_sweep"

EXTRA = '''

import sys
import threading
GATE = threading.Event()
PLAN_GATE = threading.Event()
PLAN_GATE.set()


class Gated(Artifact):
    n: int


@flow.rule(Gated)
def gated(c):
    PLAN_GATE.wait(10)          # planning it can be held up
    return lambda out: Gated(n=1)


class Slow(Artifact):
    n: int


@flow.rule(Slow)
def slow(c):
    def run(out):
        sh(["echo", "slow rule started"])
        GATE.wait(10)
        return Slow(n=1)
    return run


class Quits(Artifact):
    n: int


@flow.rule(Quits)
def quits(c):
    def run(out):
        sys.exit(3)
    return run


@flow.action
def hello(c):
    """Say hello to an ELF."""
    e = c.need(Elf)
    def run(work):
        sh(["echo", "hello", e.elf])
        print("printed by the action")
    return run
'''


@pytest.fixture
def app(tmp_path, monkeypatch):
    d = tmp_path / "cpu_sweep"
    shutil.copytree(EXAMPLE, d, ignore=shutil.ignore_patterns("build", ".crossflow", "results", "__pycache__"))
    (d / "crossflow.py").write_text((d / "crossflow.py").read_text() + EXTRA)
    monkeypatch.chdir(d)
    a = App(pycrossflow.load())
    a.sync = True    # state() waits for the planner; test_the_page_never_waits_for_a_plan doesn't
    return a


def wait(app, n, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        job = next(j for j in app.jobs if j.n == n)
        if job.status != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def by_kind(state, kind):
    return [n for n in state["nodes"] if n["kind"] == kind]


def test_build_plan_and_state(app):
    assert app.state()["nodes"] == []
    job = wait(app, app.command("xflow get elf sw.bench=*")["job"])
    assert job.status == "done" and "coremark" in job.output and "built" in job.output
    st = app.state()
    assert [n["status"] for n in by_kind(st, "elf")] == ["fresh"] * 3
    assert all(n["stored"] for n in by_kind(st, "elf"))
    assert st["requests"][0]["line"] == "get elf 'sw.bench=*'" and len(st["requests"][0]["nodes"]) == 3

    assert app.command("get cycles sw.bench=coremark --dry") == {"watched": True}
    st = app.state()
    (cyc,) = by_kind(st, "cycles")
    assert cyc["status"] == "missing" and cyc["action"] == "build" and not cyc["stored"]
    assert len(cyc["deps"]) == 2 and "get cycles sw.bench=coremark" in [r["line"] for r in st["requests"]]
    assert json.loads((app.store.base / "web.json").read_text())["requests"][1] == "get cycles sw.bench=coremark"

    app.unwatch("get cycles sw.bench=coremark")
    assert by_kind(app.state(), "cycles") == []


def test_request_outcomes_and_errors(app):
    app.command("get closed_bitstream target=sky130,arty_a7 --dry")
    (req,) = app.state()["requests"]
    assert req["outcomes"] == {"n/a": 1, "pending": 1}    # arty_a7: dynamic dep, not built yet
    assert "when=Fpga" in req["reason"]
    with pytest.raises(FlowError, match="did you mean 'cycles'"):
        app.command("get cylces")
    with pytest.raises(FlowError, match="unknown key 'cpu.icahce'"):
        app.command("get cycles cpu.icahce=1")
    with pytest.raises(FlowError, match="arguments are required: kind"):
        app.command("get")
    with pytest.raises(FlowError, match="already running"):
        app.command("web")


def test_node_details_and_log(app):
    wait(app, app.command("get cycles sw.bench=median")["job"])
    st = app.state()
    (elf,) = by_kind(st, "elf")
    d = app.node(elf["id"])
    assert d["kind"] == "elf" and d["reads"]["sw.bench"] == "median" and d["entry"] == d["fp"]
    assert str(d["fields"]["elf"]).endswith("prog.elf") and list(d["files"]) == ["sw/bench/median.c", "sw/lib/util.c"]
    (cyc,) = by_kind(st, "cycles")
    assert {x["kind"] for x in app.node(cyc["id"])["deps"]} == {"simulator", "elf"}
    log = app.log(elf["id"], None, 0)
    assert "$ riscv64-unknown-elf-gcc" in log["text"] and log["offset"] == log["size"] > 0
    assert app.log(elf["id"], None, log["offset"])["text"] == ""
    with pytest.raises(FlowError, match="unknown node"):
        app.node("nope")


def test_text_commands(app):
    job = wait(app, app.command("ls")["job"])
    assert job.status == "done" and job.output.startswith("groups\n") and "hello" in job.output
    assert "\x1b[" not in job.output                              # captured: no terminal styles
    job = wait(app, app.command("show elf sw.bench=dhrystone")["job"])
    assert re.search(r"status\s+missing -> build", job.output)


def test_live_status_and_action_log(app):
    gate = sys.modules["crossflow"].GATE
    n = app.command("get slow")["job"]
    for _ in range(100):
        nodes = by_kind(app.state(), "slow")
        if nodes and nodes[0]["status"] == "running":
            break
        time.sleep(0.05)
    assert nodes[0]["status"] == "running" and app.state()["busy"]
    assert "slow rule started" in app.log(nodes[0]["id"], None, 0)["text"]
    with pytest.raises(FlowError, match="jobs are running"):
        app.reload()
    gate.set()
    assert wait(app, n).status == "done"
    assert by_kind(app.state(), "slow")[0]["status"] == "fresh"

    job = wait(app, app.command("do hello sw.bench=coremark")["job"])
    assert job.status == "done" and job.action_log.name == "action.log"
    assert "hello" in app.log(None, str(job.n), 0)["text"]
    assert "printed by the action" in app.log(None, str(job.n), 0)["text"]
    with pytest.raises(FlowError, match="an action takes one point, got 3"):
        app.command("do hello sw.bench=*")


def test_failures_and_orphans(app, tmp_path):
    (Path("tools/spike")).write_text("#!/bin/sh\necho spike broke; exit 1\n")
    job = wait(app, app.command("get cycles exec=iss")["job"])
    assert job.status == "failed"
    st = app.state()
    (cyc,) = by_kind(st, "cycles")
    assert cyc["status"] == "failed" and "CommandFailed" in cyc["reason"]
    assert "spike broke" in app.log(cyc["id"], None, 0)["text"]   # from failed/
    app.clear()
    assert by_kind(app.state(), "cycles")[0]["status"] == "missing"

    wait(app, app.command("get elf")["job"])
    old = {n["id"] for n in by_kind(app.state(), "elf")}
    src = Path("crossflow.py").read_text().replace("@flow.rule(Elf)", "@flow.rule(Elf, version=2)")
    Path("crossflow.py").write_text(src)
    app.reload()
    st = app.state()
    orphans = [n for n in by_kind(st, "elf") if n["status"] == "orphan"]
    assert {n["id"] for n in orphans} == old and "no longer produces it" in orphans[0]["reason"]
    assert str(app.node(orphans[0]["id"])["fields"]["elf"]).endswith("prog.elf")   # still decodable


def test_http(app):
    srv = server(app.flow, port=0)
    srv.RequestHandlerClass.app = app
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(path, body=None):
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
    try:
        code, body = call("/api/describe")
        assert code == 200 and "cycles" in json.loads(body)["kinds"]
        code, body = call("/api/command", {"line": "get elf --dry"})
        assert code == 200 and json.loads(body) == {"watched": True}
        code, body = call("/api/state")
        assert code == 200 and by_kind(json.loads(body), "elf")[0]["status"] == "missing"
        # polled state: gzipped, and an empty 304 while unchanged
        with urllib.request.urlopen(urllib.request.Request(base + "/api/state", headers={"Accept-Encoding": "gzip"})) as r:
            tag, zipped = r.headers["ETag"], r.headers["Content-Encoding"] == "gzip"
            assert zipped and json.loads(gzip.decompress(r.read()))["nodes"]
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(base + "/api/state", headers={"If-None-Match": tag}))
        assert e.value.code == 304
        code, body = call("/api/command", {"line": "get cylces"})
        assert code == 400 and "did you mean 'cycles'" in json.loads(body)["error"]
        assert call("/api/nope")[0] == 404
        assert call("/../pyproject.toml")[0] in (404, 503)
        code, body = call("/")
        assert code in (200, 503) and (b"<html" in body.lower() or b"not built" in body)
    finally:
        srv.shutdown()


def test_built_page_is_complete():
    """The committed build (npm run build in webui/) references assets that exist."""
    import re
    from pycrossflow.web import STATIC
    index = (STATIC / "index.html").read_text()
    refs = re.findall(r'(?:src|href)="\./(assets/[^"]+)"', index)
    assert len(refs) == 2 and all((STATIC / r).is_file() for r in refs)
    notices = (STATIC / "THIRD_PARTY_LICENSES.md").read_text()   # MIT: the bundled code's notices ship too
    assert "preact" in notices and "@dagrejs/dagre" in notices and "Permission is hereby granted" in notices


def test_uses_are_transitive_and_include_when_selections(app):
    wait(app, app.command("get cycles cpu=picorv32,turvo32 exec=verilator,iss sw.bench=median")["job"])
    st = app.state()
    elf = by_kind(st, "elf")[0]
    assert elf["uses"]["sw.bench"] == ["median"] and "cpu.top" not in elf["uses"]   # elf ignores the cpu
    cyc = {(n["uses"]["exec"][0], tuple(n["uses"].get("cpu.top", []))): n for n in by_kind(st, "cycles")}
    assert set(cyc) == {("verilator", ("picorv32",)), ("verilator", ("turvo32_top",)), ("iss", ())}
    assert cyc[("iss", ())]["uses"]["sw.isa"] == ["rv32imc"]          # through the iss simulator
    assert {"cpu.icache", "sw.flags", "exec"} <= set(cyc[("verilator", ("picorv32",))]["uses"])
    assert cyc[("verilator", ("picorv32",))]["uses"]["cpu"] == ["picorv32"]   # the variant, by name
    assert "cpu" not in elf["uses"] and "cpu" not in cyc[("iss", ())]["uses"]


def test_plans_only_when_something_changed(app, monkeypatch):
    import pycrossflow.web as web
    plans = []
    full = App._plan_full
    monkeypatch.setattr(App, "_plan_full", lambda self, *a: (plans.append(1), full(self, *a))[1])
    monkeypatch.setattr(web, "CHECK", 0)

    app.state(), app.state()
    assert len(plans) == 1                        # nothing changed since
    app.command("get elf sw.bench=coremark --dry")
    assert by_kind(app.state(), "elf")[0]["status"] == "missing" and len(plans) == 1   # a new request alone

    app.flow.get("elf", {"sw.bench": "coremark"})  # built behind the UI's back, as from a terminal
    app.checked = 0
    assert by_kind(app.state(), "elf")[0]["status"] == "fresh" and len(plans) == 2     # the store changed
    app.checked = 0
    app.state()
    assert len(plans) == 2                        # checked again: nothing changed
    src = Path("sw/bench/coremark.c")
    src.write_text(src.read_text() + "\n// edited\n")
    app.checked = 0
    assert by_kind(app.state(), "elf")[0]["status"] == "stale" and len(plans) == 3     # an input changed
    app.state(fresh=True)
    assert len(plans) == 4                        # the page asked

    # a running job: no checks; its engine gives the statuses; when it ends, one plan
    gate = sys.modules["crossflow"].GATE
    n = app.command("get slow")["job"]
    for _ in range(100):
        if [x["status"] for x in by_kind(app.state(), "slow")] == ["running"]:
            break
        time.sleep(0.05)
    during = len(plans)
    app.checked = 0
    assert [x["status"] for x in by_kind(app.state(), "slow")] == ["running"] and len(plans) == during
    gate.set()
    wait(app, n)
    assert by_kind(app.state(), "slow")[0]["status"] == "fresh" and len(plans) == during + 1


def test_check_runs_as_a_job(app):
    wait(app, app.command("get cycles sw.bench=coremark")["job"])
    job = wait(app, app.command("xflow check")["job"])
    assert job.status == "done" and "4 results checked: no absolute paths" in job.output
    job = wait(app, app.command("check nope")["job"])
    assert job.status == "failed" and "nope" in job.error


def test_a_job_on_another_machine(app, tmp_path):
    other = tmp_path / "elsewhere"   # another checkout, on this machine
    shutil.copytree(app.flow.root, other)
    job = wait(app, app.command(f"get cycles sw.bench=coremark --on {other} --workers={other}")["job"])
    assert job.status == "done", job.error
    assert not list(app.flow.root.glob("build/store/*/*/obj")) and len(list(other.glob("build/store/*/*/result.json"))) == 4
    s = app.state()
    assert s["requests"][0]["line"] == "get cycles sw.bench=coremark" and by_kind(s, "cycles")[0]["status"] == "fresh"


def test_what_other_machines_say_is_shown_while_a_job_runs(app, tmp_path):
    other, hub = tmp_path / "elsewhere", tmp_path / "hub"
    shutil.copytree(app.flow.root, other)
    hub.mkdir()
    n = app.command(f"get slow --on {other} --hub={hub}")["job"]
    job = app.jobs[n - 1]
    end = time.time() + 20
    while f"{other}: build slow" not in job.output:
        assert time.time() < end and job.status == "running", job.output + job.error
        time.sleep(0.02)
    runs = wait(app, app.command(f"runs {other}")["job"])
    assert "running" in runs.output and "slow" in runs.output
    assert "stopped" in wait(app, app.command(f"runs {other} --stop {runs.output.split('since')[1].split()[0]}")["job"]).output
    job = wait(app, n)
    assert job.status == "failed" and app.state()["requests"][0]["line"] == "get slow"
    assert "removed 0" in wait(app, app.command(f"gc --hub {hub} --days 3")["job"]).output
    with pytest.raises(FlowError, match="in a terminal"):
        app.command(f"runs {other} --log 1")


def test_gc_is_refused_while_a_job_builds(app):
    n = app.command("get slow")["job"]
    while not list(app.flow.root.glob("build/store/*/*/crossflow.log")):
        time.sleep(0.02)
    gc = wait(app, app.command("gc")["job"])
    assert gc.status == "failed" and "in use by a build or an action" in gc.error
    sys.modules["crossflow"].GATE.set()
    assert wait(app, n).status == "done"
    assert wait(app, app.command("gc")["job"]).output == "gc: kept 1 entries, removed 0\n"


def test_a_dep_the_job_skips_is_not_queued(app):
    mod = sys.modules["crossflow"]

    class Late(pycrossflow.Artifact):
        n: int

    @app.flow.rule(Late)
    def late(c):
        cy = c.need(mod.Cycles)
        return lambda out: mod.GATE.wait(10) and Late(n=cy.cycles)
    wait(app, app.command("get cycles sw.bench=coremark")["job"])
    (elf,) = by_kind(app.state(), "elf")
    shutil.rmtree(app.store.dir / elf["id"])
    app.state(fresh=True)
    n = app.command("get late sw.bench=coremark")["job"]
    for _ in range(100):
        now = {x["kind"]: x["status"] for x in app.state()["nodes"]}
        if now.get("late") == "running":
            break
        time.sleep(0.05)
    assert now["late"] == "running" and now["cycles"] == "fresh" and now["elf"] == "missing"   # not "queued"
    mod.GATE.set()
    wait(app, n)
    now = {x["kind"]: x["status"] for x in app.state()["nodes"]}
    assert now["late"] == "fresh" and now["elf"] == "missing"


def test_the_page_never_waits_for_a_plan(app):
    mod = sys.modules["crossflow"]
    wait(app, app.command("get gated")["job"])
    wait(app, app.command("get elf sw.bench=coremark")["job"])
    fresh = App(app.flow)          # a new server: nothing planned yet, and planning is held up
    mod.PLAN_GATE.clear()
    try:
        t0 = time.time()
        for _ in range(100):
            st = fresh.state()
            if st["nodes"]:
                break
            time.sleep(0.05)
        assert time.time() - t0 < 5 and st["planning"]
        assert {n["status"] for n in st["nodes"]} == {"checking"} and len(st["nodes"]) == 2   # elf, gated
        t0 = time.time()
        assert fresh.command("ls")["job"] and fresh.command("get cycles sw.bench=median --dry")
        assert time.time() - t0 < 2                # commands don't queue behind the plan
    finally:
        mod.PLAN_GATE.set()
    for _ in range(200):
        st = fresh.state()
        if not st["planning"] and st["requests"]:
            break
        time.sleep(0.05)
    status = {n["point"].get("sw.bench"): n["status"] for n in by_kind(st, "elf")}
    assert status == {"coremark": "fresh", "median": "missing"} and by_kind(st, "cycles")

def test_paths_open_as_files(app):
    wait(app, app.command("get elf sw.bench=coremark")["job"])
    (elf,) = by_kind(app.state(), "elf")
    d = app.node(elf["id"])
    assert d["paths"] == [str(d["fields"]["elf"])] and d["paths"][0].endswith("prog.elf")
    assert app.file(d["fields"]["elf"]).is_file() and app.file("sw/bench").is_dir()
    with pytest.raises(PermissionError, match="outside the project"):
        app.file("/etc/passwd")
    with pytest.raises(PermissionError, match="outside the project"):
        app.file("sw/../../x")
    with pytest.raises(FileNotFoundError):
        app.file("sw/nope.c")

    srv = server(app.flow, port=0)
    srv.RequestHandlerClass.app = app
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/api/file?path="
    try:
        import urllib.parse
        r = urllib.request.urlopen(base + urllib.parse.quote(str(Path("sw/bench/coremark.c").resolve())))
        assert r.headers["Content-Type"] == "text/plain; charset=utf-8" and "Content-Security-Policy" not in r.headers
        assert r.read() == Path("sw/bench/coremark.c").read_bytes()
        r = urllib.request.urlopen(base + "sw/bench")
        page = r.read().decode()
        assert r.headers["Content-Security-Policy"] == "sandbox" and "coremark.c</a>" in page and "../</a>" in page
        for path, code in (("/etc/passwd", 403), ("sw/nope.c", 404)):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(base + path)
            assert e.value.code == code
    finally:
        srv.shutdown()


def test_a_job_always_finishes(app):
    """A rule that exits doesn't leave its job (and the page's fast polling) running forever."""
    job = wait(app, app.command("get quits")["job"])
    assert job.status == "failed" and not app.state()["busy"]


def test_running_nodes_blink_in_steps():
    """A smooth animation in the graph's SVG repaints it every frame while a job runs."""
    css = next((Path(pycrossflow.__file__).parent / "webui/assets").glob("*.css")).read_text()
    pulse = re.search(r"\.node\.running[^{]*\{[^}]*animation:([^;}]*)", css).group(1)
    assert "step" in pulse and "ease" not in pulse, pulse


def test_jobs_carry_structured_results(app):
    job = wait(app, app.command("get elf sw.bench=coremark,dhrystone")["job"])
    res = job.json()["result"]
    assert res["type"] == "get" and res["kind"] == "elf" and res["swept"] == ["sw.bench"]
    rows = {r["point"]["sw.bench"]: r for r in res["rows"]}
    elf_ids = {n["id"] for n in by_kind(app.state(), "elf")}
    assert rows["coremark"]["status"] == "built" and rows["coremark"]["id"] in elf_ids
    assert str(rows["coremark"]["fields"]["elf"]).endswith("prog.elf")
    assert rows["coremark"]["paths"] == [str(rows["coremark"]["fields"]["elf"])] and rows["coremark"]["out"]

    job = wait(app, app.command("show cycles sw.bench=median")["job"])
    (row,) = job.json()["result"]["rows"]
    assert job.status == "done" and re.search(r"status\s+missing -> build", job.output)   # the CLI's text too
    assert row["status"] == "missing" and row["action"] == "build" and row["fp"] and row["id"]

    job = wait(app, app.command("do hello sw.bench=coremark")["job"])
    res = job.json()["result"]
    assert res["type"] == "do" and [d["kind"] for d in res["deps"]] == ["elf"] and res["work"]
    json.dumps([j.json() for j in app.jobs], default=str)       # all of it goes out as JSON


def test_outdated_builds_and_rebuild(app):
    assert wait(app, app.command("get elf sw.bench=median")["job"]).status == "done"
    src = Path("crossflow.py").read_text()
    src = src.replace("    isa, flags, bench = sw.isa, sw.flags, sw.bench\n",
                      "    isa, flags, bench = sw.isa, sw.flags, sw.bench\n    unused = 0\n", 1)
    src = src.replace("class Elf(Artifact):\n    elf: Path\n", "class Elf(Artifact):\n    elf: Path\n    size: int\n", 1)
    Path("crossflow.py").write_text(src.replace('return Elf(elf=out / "prog.elf")', 'return Elf(elf=out / "prog.elf", size=1)', 1))
    app.reload()
    (elf,) = by_kind(app.state(), "elf")
    assert elf["status"] == "outdated"
    d = app.node(elf["id"])
    assert d["absent"] == ["size"] and "size" not in d["fields"]

    job = wait(app, app.command("get elf sw.bench=median")["job"])    # reused, with the warning
    assert job.status == "done" and "outdated" in job.output and by_kind(app.state(), "elf")[0]["status"] == "outdated"
    assert app.parse("get elf --rebuild sw.bench=median").assign == ["sw.bench=median"]
    job = wait(app, app.command("get elf sw.bench=median --rebuild=elf")["job"])
    assert job.status == "done" and by_kind(app.state(), "elf")[0]["status"] == "fresh"
    assert app.node(elf["id"])["absent"] == []
