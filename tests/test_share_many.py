"""Several workers and several runs on them (SPEC 8.5): sharing capacities, choosing, looking after them."""
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from pycrossflow.cli import main
from pycrossflow.share import queue
from test_share import PROJECT, get, lab, until  # noqa: F401 (lab is a fixture)


@pytest.fixture
def small(lab):  # noqa: F811
    """Machines with room for one bitstream at a time."""
    for m in ("here", "lab1", "lab2"):
        (lab[m] / "crossflow.py").write_text(PROJECT.replace("Flow()", 'Flow(resources={"cpu": 2, "ram": 8})')
                                             .replace("@flow.rule(Bitstream, heavy=True)",
                                                      '@flow.rule(Bitstream, heavy=True, resources={"cpu": 2, "ram": 5})'))
    return lab


def runs(capfd, *args, code=0):
    assert main(["runs", *args, "--json"]) == code
    return json.loads(capfd.readouterr().out)


def hold(lab, *machines, kind="bitstream"):  # noqa: F811
    for m in machines:
        (lab[m] / f"hold-{kind}").touch()


def go(lab, *machines, kind="bitstream"):  # noqa: F811
    for m in machines:
        (lab[m] / f"hold-{kind}").unlink()


def test_runs_share_a_machine(small, capfd):
    hold(small, "lab1")
    ps = [small.start("get", "bitstream", f"cfg.seed={s}", "--on", small.spec("lab1")) for s in (1, 2, 3)]

    def builds():
        return [b["runs"] for b in runs(capfd, small.spec("lab1"))["lab1"]["builds"]]
    until(lambda: sorted(builds()) == [False, False, True])
    assert small.builds("lab1").count("bitstream") == 1
    go(small, "lab1")
    out = "".join(p.communicate(timeout=30)[0] for p in ps)
    assert [p.returncode for p in ps] == [0, 0, 0] and small.builds("lab1").count("bitstream") == 3
    assert "waiting for its turn (2 of 2 cpu, 5 of 8 ram in use)" in out
    assert builds() == []


def test_the_first_free_machine_builds(small, capfd):
    both = small.spec("lab1", "lab2")
    hold(small, "lab1", "lab2")
    ps = []
    for seed, there in ((1, "lab1"), (2, "lab2")):
        ps.append(small.start("get", "bitstream", f"cfg.seed={seed}", "--on", both))
        until(lambda: "bitstream" in small.builds(there), there)
    third = small.start("get", "bitstream", "cfg.width=9", "--on", both)   # both busy, so the first
    until(lambda: "building on lab1" in third.stdout.readline())
    until(lambda: any(not b["runs"] for b in runs(capfd, small.spec("lab1"))["lab1"]["builds"]))
    fourth = small.start("get", "bitstream", "cfg.width=10", "--on", both)   # nothing waits on lab2
    until(lambda: "building on lab2" in fourth.stdout.readline())
    go(small, "lab1", "lab2")
    outs = [p.communicate(timeout=30)[0] for p in (*ps, third, fourth)]
    assert "building on lab1" in outs[0] and "building on lab2" in outs[1] and all("fetched bitstream" in o for o in outs)


def test_a_run_is_found_where_it_is(small, capfd):
    hold(small, "lab2")
    (r,), err = get(capfd, "bitstream", "--on", small.spec("lab2"), "--detach")
    until(lambda: "bitstream" in small.builds("lab2"))
    p = small.start("get", "bitstream", "--on", small.spec("lab1", "lab2"))
    until(lambda: "lab2: build files" in p.stdout.readline())
    go(small, "lab2")
    assert "fetched bitstream" in p.communicate(timeout=30)[0] and small.builds("lab1") == []


def test_a_machine_with_other_sources_is_passed_over(lab, capfd):  # noqa: F811
    (lab["lab1"] / "rtl/a.sv").write_text("module old; endmodule\n")
    (r,), err = get(capfd, "bitstream", "--on", lab.spec("lab1", "lab2"))
    assert "warning: lab1 would build something else: files: file rtl/a.sv differs" in err
    assert lab.builds("lab1") == [] and "bitstream" in lab.builds("lab2")


def test_one_command_stays_on_one_machine(lab, capfd):  # noqa: F811
    (r,), err = get(capfd, "best", "--on", lab.spec("lab1", "lab2"))
    assert err.count("building on lab1") == 1 and lab.builds("lab2") == [] and r["fields"]["seed"] == 3


def test_looking_after_runs(small, capfd):
    hold(small, "lab1")
    get(capfd, "bitstream", "cfg.seed=1,2", "--on", small.spec("lab1"), "--detach")
    get(capfd, "netlist", "cfg.width=9", "--on", small.spec("lab2"), "--detach")
    until(lambda: "bitstream" in small.builds("lab1"))
    until(lambda: runs(capfd, small.spec("lab2"))["lab2"]["runs"][0]["state"] == "done")
    (r,) = runs(capfd, small.spec("lab1", "lab2"))["lab1"]["runs"]
    assert r["state"] == "running" and r["want"] == [["bitstream", {"cfg.seed": 1}], ["bitstream", {"cfg.seed": 2}]]
    assert main(["runs", small.spec("lab1", "lab2")]) == 0
    out = capfd.readouterr().out
    assert "lab1  2/2 cpu, 5/8 ram in use\n" in out and "bitstream cfg.seed=1 (+1)" in out
    assert "lab2  0/2 cpu, 0/8 ram in use\n" in out and "done" in out
    assert main(["gc", "--on", small.spec("lab1", "lab2")]) == 1   # lab1 is at work
    out = capfd.readouterr().out
    assert "in use by a build" in out and "lab2: kept 2 entries, removed 0" in out
    assert main(["runs", small.spec("lab1"), "--stop", r["run"][:5]]) == 0
    assert capfd.readouterr().out == f"lab1: {r['run']} stopped\n"
    assert runs(capfd, small.spec("lab1"))["lab1"]["runs"][0]["state"] == "failed"
    assert main(["runs", small.spec("lab1"), "--log", r["run"][:5]]) == 0
    assert "build bitstream" in capfd.readouterr().out
    assert main(["runs", small.spec("lab1"), "--stop", "nope"]) == 2


def test_in_the_background_on_this_machine(lab, capfd):  # noqa: F811
    hold(lab, "here", kind="netlist")
    (r,), err = get(capfd, "bitstream", "--on", ".", "--detach")
    until(lambda: "netlist" in lab.builds("here"))
    assert [x["state"] for x in runs(capfd)["here"]["runs"]] == ["running"]
    go(lab, "here", kind="netlist")
    (r,), err = get(capfd, "bitstream", "--on", ".")
    assert r["status"] == "fresh" and "fetched" not in err and lab.builds("here") == ["files", "netlist", "bitstream"]
    assert not list((lab.here / "build/store").glob("*/.fetch*"))


def test_machines_are_named_from_where_the_command_is_given(lab, capfd):  # noqa: F811
    os.chdir("rtl")
    (r,), err = get(capfd, "netlist", "--on", os.path.relpath(lab["lab1"]))
    assert lab.builds("lab1") == ["files", "netlist"]


# ---- the queue ---------------------------------------------------------------------------

def test_first_come_first_served(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "DIR", tmp_path / "q")
    order, caps = [], {"cpu": 4}

    def build(name, cpu, secs):
        with queue.hold({"cpu": cpu}, name, caps, "me"):
            order.append(name)
            assert queue.used(queue.tickets())["cpu"] <= 4
            time.sleep(secs)
    ts = []
    for job in (("a", 1, 1.5), ("big", 9, 0), ("b", 1, 0), ("c", 1, 0)):   # big: more than there is, so alone
        ts.append(threading.Thread(target=build, args=job))
        ts[-1].start()
        until(lambda: len(queue.tickets()) == len(ts) or order[-1:] == ["c"])
    for t in ts:
        t.join()
    assert order[:2] == ["a", "big"] and sorted(order[2:]) == ["b", "c"] and queue.tickets() == []


def test_what_a_dead_process_held_is_free(tmp_path, monkeypatch):
    monkeypatch.setattr(queue, "DIR", tmp_path / "q")
    code = ("from pycrossflow.share import queue; import time\n"
            "with queue.hold({'cpu': 4}, 'x', {'cpu': 4}, 'me'): print('has it', flush=True); time.sleep(60)")
    p = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "XFLOW_QUEUE": str(tmp_path / "q")}, stdout=subprocess.PIPE)
    p.stdout.readline()
    assert [t["demand"] for t in queue.tickets()] == [{"cpu": 4}]
    p.kill()
    p.wait()
    with queue.hold({"cpu": 4}, "y", {"cpu": 4}, "me"):
        assert [t["label"] for t in queue.tickets()] == ["y"]
