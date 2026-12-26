"""A hub that several people's commands share (SPEC 8.5). `lab1` and `lab2` are two people's machines
here, or workers; the hub is a folder on the machine `hub`."""
import contextlib
import json
import os
import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pycrossflow.cli import main
from pycrossflow.config import FlowError
from pycrossflow.share.hub import Hub
from pycrossflow.share.place import ASK, CLAIM, Place
from pycrossflow.store import Store
from test_share import REAL, get, lab, until  # noqa: F401 (lab is a fixture)


@pytest.fixture
def farm(lab, monkeypatch):  # noqa: F811
    (lab.root / "hub/x").mkdir(parents=True)
    lab.hub = lab.root / "hub/x"
    lab.at = f"hub:{lab.hub}"
    return lab


def other(lab, m, *args, **env):  # noqa: F811
    """`xflow ARGS`, given by somebody at the machine `m`."""
    return subprocess.Popen([sys.executable, "-c", "import sys; from pycrossflow.cli import main; sys.exit(main())", *args],
                            cwd=lab[m], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env={**os.environ, **env}, start_new_session=True)


def said(p, code=0):
    out = p.communicate(timeout=40)[0]
    assert p.returncode == code, out
    return out


def entries(hub):
    kinds = [json.loads(p.read_text())["kind"] for p in (hub / "store").glob("*/*/meta.json")]
    assert not list(hub.glob("store/*/.fetch*"))
    return sorted(kinds)


def claims(hub):
    return sorted(p.name for p in (hub / "store").glob("*/.claim-*"))


def hold(lab, m, kind="bitstream"):  # noqa: F811
    (lab[m] / f"hold-{kind}").touch()


def go(lab, m, kind="bitstream"):  # noqa: F811
    (lab[m] / f"hold-{kind}").unlink()


def test_what_one_builds_others_fetch(farm, capfd):
    (r,), err = get(capfd, "bitstream", "--hub", farm.at)
    assert "sending bitstream" in err and "sending netlist" in err and claims(farm.hub) == []
    # the netlist names the file list, so that came along
    assert entries(farm.hub) == ["bitstream", "files", "netlist"]
    out = said(other(farm, "lab1", "get", "bitstream", "--hub", farm.at))
    assert "fetched bitstream" in out and farm.builds("lab1") == [] and "sending" not in out
    out = said(other(farm, "lab2", "get", "bitstream", "cfg.seed=2", "--hub", farm.at))   # of somebody else's netlist
    assert "fetched netlist" in out and farm.builds("lab2") == ["bitstream"]
    assert entries(farm.hub) == ["bitstream", "bitstream", "files", "netlist"]


def test_what_is_here_already_is_shared(farm, capfd):
    get(capfd, "bitstream")
    (r,), err = get(capfd, "bitstream", "--hub", farm.at)
    assert r["status"] == "fresh" and entries(farm.hub) == ["bitstream", "files", "netlist"]
    (r,), err = get(capfd, "bitstream", "--hub", farm.at)
    assert "sending" not in err
    (farm.here / "rtl/a.sv").write_text("module b; endmodule\n")   # the netlist is sticky: stale, so for nobody else
    (r,), err = get(capfd, "netlist", "--hub", farm.at)
    assert "reusing stale netlist" in err and "sending" not in err


def test_two_people_dont_build_the_same(farm, capfd):
    hold(farm, "lab1")
    a = other(farm, "lab1", "get", "bitstream", "--hub", farm.at)
    until(lambda: "bitstream" in farm.builds("lab1") and len(claims(farm.hub)) == 1)
    main(["get", "bitstream", "--hub", farm.at, "--dry"])
    assert "; would wait for it" in capfd.readouterr().err
    b = farm.start("get", "bitstream", "--hub", farm.at)
    line = b.stdout.readline()
    assert ": being built by " in line and "; waiting for it (--rebuild bitstream doesn't)" in line
    go(farm, "lab1")
    assert "sending bitstream" in said(a) and "fetched bitstream" in said(b)
    assert farm.builds("here") == [] and claims(farm.hub) == []


def test_who_doesnt_want_to_wait(farm, capfd):
    hold(farm, "lab1")
    a = other(farm, "lab1", "get", "bitstream", "--hub", farm.at)
    until(lambda: "bitstream" in farm.builds("lab1"))
    (r,), err = get(capfd, "bitstream", "--hub", farm.at, "--rebuild", "bitstream")
    assert r["status"] == "built" and farm.builds("here") == ["bitstream"]
    go(farm, "lab1")
    said(a)


def test_a_build_that_fails_is_up_to_others(farm, capfd):
    hold(farm, "lab1")
    a = other(farm, "lab1", "get", "bitstream", "cfg.seed=8", "--hub", farm.at)
    until(lambda: "bitstream" in farm.builds("lab1"))
    b = farm.start("get", "bitstream", "cfg.seed=8", "--hub", farm.at)
    assert "waiting" in b.stdout.readline()
    go(farm, "lab1")
    said(a, 1)
    assert "not finished by " in said(b, 1) and farm.builds("here") == ["bitstream"] and claims(farm.hub) == []


def test_that_it_cant_be_built_is_shared_too(farm, capfd):
    get(capfd, "bitstream", "cfg.seed=7", "--hub", farm.at)
    out = said(other(farm, "lab1", "get", "bitstream", "cfg.seed=7", "--hub", farm.at))
    assert "seven" in out and farm.builds("lab1") == []


@pytest.mark.parametrize("how", [signal.SIGINT, signal.SIGKILL])
def test_who_gives_up_keeps_nobody_waiting(farm, capfd, how):
    hold(farm, "lab1")
    env = {"PYTHONPATH": f"{farm.root / 'short'}:{os.environ['PYTHONPATH']}"}   # claims that run out soon
    (farm.root / "short").mkdir()
    (farm.root / "short/sitecustomize.py").write_text("from pycrossflow.share.place import Place\nPlace.lease = 2\n")
    a = other(farm, "lab1", "get", "bitstream", "--hub", farm.at, **env)
    until(lambda: "bitstream" in farm.builds("lab1"))
    time.sleep(3)   # longer than they hold: they are renewed
    b = farm.start("get", "bitstream", "--hub", farm.at)
    assert "waiting" in b.stdout.readline()
    os.killpg(a.pid, how)
    a.wait(20)
    assert "not finished by " in said(b) and farm.builds("here") == ["bitstream"]


def test_builds_elsewhere(farm, capfd):
    (r,), err = get(capfd, "bitstream", "--on", farm.spec("lab1"), "--hub", farm.at)
    assert "sending bitstream" in err and "sending netlist" in err and farm.builds("here") == []
    assert entries(farm.hub) == ["bitstream", "files", "netlist"] and claims(farm.hub) == []
    out = said(other(farm, "here", "get", "bitstream", "cfg.seed=2", "--on", farm.spec("lab2"), "--hub", farm.at))
    assert "sending netlist" in out and farm.builds("lab2") == ["bitstream"]


def test_two_people_and_two_workers(farm, capfd):
    """Each `--on` run claims all it builds, or nothing."""
    hold(farm, "lab1", "netlist")
    ours = farm.start("get", "bitstream", "cfg.seed=1,2", "--on", farm.spec("lab1"), "--hub", farm.at)
    until(lambda: "netlist" in farm.builds("lab1"))
    assert len(claims(farm.hub)) == 3
    shutil.copytree(farm.here, farm["theirs"], ignore=shutil.ignore_patterns("build"))
    theirs = other(farm, "theirs", "get", "bitstream", "cfg.seed=2,3", "--on", f"lab2:{farm['lab2']}", "--hub", farm.at)
    line = theirs.stdout.readline()
    assert "being built by " in line and " on lab1; waiting" in line
    assert len(claims(farm.hub)) == 3
    go(farm, "lab1", "netlist")
    assert "2 fresh" in said(ours)
    out = said(theirs)
    assert "2 fresh" in out and farm.builds("lab2") == ["bitstream"] and claims(farm.hub) == []
    assert entries(farm.hub) == ["bitstream", "bitstream", "bitstream", "files", "netlist"]


def test_a_detached_run_stays_claimed(farm, capfd):
    hold(farm, "lab1")
    get(capfd, "bitstream", "--on", farm.spec("lab1"), "--hub", farm.at, "--detach")
    until(lambda: "bitstream" in farm.builds("lab1"))
    assert {int(p.read_text().split()[0]) > time.time() + 80000 for p in farm.hub.glob("store/*/.claim-*")} == {True}
    b = other(farm, "lab2", "get", "bitstream", "--hub", farm.at)
    assert " on lab1; waiting" in b.stdout.readline()
    go(farm, "lab1")
    (r,), err = get(capfd, "bitstream", "--on", farm.spec("lab1"), "--hub", farm.at)   # who started it picks it up
    assert r["status"] == "fresh" and "sending bitstream" in err
    assert "fetched bitstream" in said(b) and claims(farm.hub) == []


def test_an_entry_that_is_no_good(farm, capfd):
    get(capfd, "bitstream", "--hub", farm.at)
    for p in (farm.hub / "store").glob("*/*/result.json"):
        p.write_text("{}")
    shutil.rmtree(farm.here / "build")
    said(other(farm, "here", "get", "bitstream", "--on", farm.spec("lab1"), "--hub", farm.at))
    assert farm.builds("lab1") == ["files", "netlist", "bitstream"]
    said(other(farm, "lab2", "get", "bitstream", "--hub", farm.at))
    assert farm.builds("lab2") == ["files", "netlist", "bitstream"]


def test_a_hub_that_is_off_is_only_missed(farm, capfd):
    if REAL:
        pytest.skip("test_share does this with real servers")
    (farm.root / "off-hub").touch()
    (r,), err = get(capfd, "bitstream", "--hub", farm.at)
    assert r["status"] == "built" and err.count("going on without it") == 1


def test_not_every_folder_is_a_hub(farm, capfd):
    (farm.hub / "thesis.tex").touch()
    assert main(["get", "bitstream", "--hub", farm.at]) == 2
    assert "isn't empty, and isn't a hub" in capfd.readouterr().err and farm.builds("here") == []
    assert main(["get", "bitstream", "--hub", farm.at + "/nope"]) == 2
    capfd.readouterr()
    (farm.hub / "thesis.tex").unlink()
    (farm.hub / "format").write_text("2\n")
    assert main(["get", "bitstream", "--hub", farm.at]) == 2
    assert "the hub has format 2, not 1" in capfd.readouterr().err
    assert main(["get", "bitstream", "--hub", "hub"]) == 2
    assert "which folder there?" in capfd.readouterr().err


def test_cleaning_a_hub(farm, capfd):
    hub = str(farm.hub)   # a mounted folder will do as well
    get(capfd, "bitstream", "cfg.seed=1,2", "--hub", hub)
    long_ago = time.time() - 40 * 86400
    for p in farm.hub.glob("store/*/.names-*"):
        os.utime(p, (long_ago, long_ago))
    said(other(farm, "lab1", "get", "bitstream", "cfg.seed=2", "--hub", hub))   # fetched, so used; and what it names
    said(other(farm, "lab1", "get", "netlist", "--hub", hub))
    assert main(["gc", "--hub", hub, "--days", "30"]) == 0
    assert "kept 3 entries (" in (out := capfd.readouterr().out) and "removed 1" in out
    assert entries(farm.hub) == ["bitstream", "files", "netlist"] and len(list(farm.hub.glob("store/*"))) == 3
    assert main(["gc", "--hub", hub]) == 2 and main(["gc", "--days", "3"]) == 2


def test_claims(tmp_path):
    a, b = (Hub(str(tmp_path) + "/", tmp_path, by) for by in ("ann@host", "bob@host"))
    assert a.reach() and b.reach()
    x, y, z = ("1" * 20, "a" * 20), ("2" * 20, "b" * 20), ("3" * 20, "c" * 20)
    assert a.claim([x, y], 100) == {}
    b.where = "lab2"
    assert b.claim([y, z], 100) == {y: f"building {a.key} ann@host -"}   # so none
    assert a.states({x: ASK, z: CLAIM}) == {} and b.states({z: ASK}) == {z: f"building {a.key} ann@host -"}
    b.release([x, y, z])   # not its own
    assert set(b.states({x: ASK, y: ASK, z: ASK})) == {x, y, z}
    a.release([x, y, z])
    assert claims(tmp_path) == []
    assert b.claim([x], 1) == {} and a.claim([x], 100) == {x: f"building {b.key} bob@host lab2"}
    time.sleep(2.1)
    assert a.claim([x], 100) == {}   # bob's has run out


def test_a_hub_that_goes_off(farm, capfd):
    hold(farm, "here")
    p = farm.start("get", "bitstream", "--hub", farm.at)
    until(lambda: "bitstream" in farm.builds("here") and len(claims(farm.hub)) == 1)
    farm.off("hub")
    go(farm, "here")
    out = said(p)
    assert "warning: hub " in out and "; the same command tries to share it again" in out
    farm.on("hub")
    (r,), err = get(capfd, "bitstream", "--hub", farm.at)
    assert r["status"] == "fresh" and "sending bitstream" in err and claims(farm.hub) == []


# ---- copies that go wrong --------------------------------------------------------------

@pytest.fixture
def copying(tmp_path):
    """An entry of 60 files on this machine, and a hub."""
    d = tmp_path / "soc/build/store" / ("1" * 20) / ("a" * 20)
    (d / "sub").mkdir(parents=True)
    for i in range(60):
        (d / f"sub/f{i}").write_text(f"{i}" * 5000)
    (d / "meta.json").write_text('{"start": 1}')
    (d / "result.json").write_text("{}")
    (tmp_path / "hub").mkdir()
    here, hub = Place(".", tmp_path / "soc"), Hub(f"{tmp_path}/hub", tmp_path / "soc", "ann")
    assert here.reach() and hub.reach()
    return here, hub, d


def test_only_a_whole_copy_counts(copying, monkeypatch):
    here, hub, d = copying
    e = ("1" * 20, "a" * 20)
    pack = Place._tar_script
    for host in (None, "elsewhere"):   # straight, or through this machine
        monkeypatch.setattr(here, "command", lambda script, login=False: ["sh", "-c", script])
        here.host = host
        for bad in ("TAR | head -c 100352; false", "TAR | head -c 30208; false", "TAR; false", "rm FP/result.json; TAR", "echo 2 > FP/meta.json; TAR"):
            # cut off at some point; an error of tar's; an entry being rebuilt; one that was rebuilt meanwhile
            (d / "result.json").write_text("{}")
            (d / "meta.json").write_text('{"start": 1}')
            monkeypatch.setattr(Place, "_tar_script", lambda self, id, fp, changed: pack(self, id, fp, changed).replace(
                f"tar -c {fp}", "{ " + bad.replace("TAR", f"tar -c {fp}").replace("FP", fp) + "; }"))
            with contextlib.suppress(FlowError):
                hub.send(here, *e)
                pytest.fail(f"{host} {bad}")
            assert hub.states({e: ASK}) == {} and not list(Path(hub.base).glob("store/*/*/*")) and claims(Path(hub.base)) == []
        monkeypatch.setattr(Place, "_tar_script", pack)
    (d / "meta.json").write_text('{"start": 1}')
    (d / "result.json").write_text("{}")
    hub.send(here, *e)
    assert hub.states({e: ASK}) == {e: "here"} and len(list(Path(hub.base).glob("store/*/*/sub/*"))) == 60


def test_what_is_used_is_kept_with_all_it_names(copying):
    here, hub, d = copying
    entries = [(str(i) * 20, c * 20) for i, c in enumerate("abcd", 1)]
    for i, fp in entries[1:]:
        (d.parents[1] / i).mkdir()
        os.system(f"cp -rp {d} {d.parents[1] / i / fp}")
    old = time.time() - 40 * 86400
    os.utime(d / "result.json", (old, old))   # built long ago, but put there now
    below: list = []
    for e in entries:   # each names the one before
        hub.send(here, *e, below)
        below = [e]
    assert "kept 4 entries" in hub.clean(30)
    names = {e: Path(hub.base, "store", e[0], f".names-{e[1]}") for e in entries}
    for p in names.values():
        os.utime(p, (old, old))
    there = Store(d.parents[4] / "other")
    assert hub.fetch(there, *entries[2])
    assert "kept 3 entries" in hub.clean(30) and not names[entries[3]].exists()


def test_a_client_that_vanishes_holds_nobody_up(copying):
    _, hub, _ = copying
    p = subprocess.Popen(hub.command(f"cd {hub.base}/store; {hub._ask_script()}"), stdin=subprocess.PIPE)   # says no more
    time.sleep(0.3)
    t = time.time()
    assert hub.states({("1" * 20, "a" * 20): ASK}) == {} and time.time() - t < 2
    p.kill()
    p.wait()
    p.stdin.close()


# ---- more of what went wrong once -------------------------------------------------------

def test_ctrl_c_while_waiting_builds_nothing(farm, capfd):
    hold(farm, "lab1")
    a = other(farm, "lab1", "get", "bitstream", "cfg.seed=1,2,3,4", "--hub", farm.at)
    until(lambda: "bitstream" in farm.builds("lab1"))
    for args in (["best"], ["best", "--on", farm.spec("lab2")], ["bitstream"], ["bitstream", "--on", farm.spec("lab2")]):
        p = farm.start("get", *args, "--hub", farm.at)
        until(lambda: "waiting" in p.stdout.readline())
        p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=5)[0]
        assert p.returncode == 130 and "\nTraceback" not in out, out
    assert farm.builds("here") == [] and farm.builds("lab2") == []
    go(farm, "lab1")
    said(a)


def test_a_closed_terminal_doesnt_keep_it_running(farm):
    p = farm.start("get", "bitstream", "--hub", farm.at)
    p.stdout.close()
    p.wait(20)
    assert claims(farm.hub) == []


def test_what_changed_while_it_was_built_isnt_given(farm, capfd):
    hold(farm, "here", "netlist")
    p = farm.start("get", "bitstream", "--hub", farm.at)
    until(lambda: "netlist" in farm.builds("here"))
    (farm.here / "rtl/a.sv").write_text("module b; endmodule\n")
    go(farm, "here", "netlist")
    said(p)
    assert "netlist" not in entries(farm.hub) and claims(farm.hub) == []


def test_what_one_command_builds_and_what_it_fetches(farm, capfd):
    """A bitstream from lab1, which hasn't got the netlist: that is built here, and given, too."""
    said(other(farm, "lab1", "get", "bitstream"))
    for p in farm["lab1"].glob("build/store/*/*/net.v"):
        shutil.rmtree(p.parents[1])
    get(capfd, "bitstream", "cfg.seed=1,2", "--workers", farm.spec("lab1"), "--hub", farm.at)
    assert entries(farm.hub) == ["bitstream", "bitstream", "files", "netlist"]


def test_rebuilt_in_a_plan_before_anything_else(farm, capfd):
    (r,), err = get(capfd, "best", "--rebuild", "bitstream", "--hub", farm.at)
    assert "warning" not in err and entries(farm.hub).count("bitstream") == 3


def test_two_terminals_in_one_checkout(farm, capfd):
    hold(farm, "lab1", "netlist")
    a = farm.start("get", "bitstream", "--on", farm.spec("lab1"), "--hub", farm.at)
    until(lambda: "netlist" in farm.builds("lab1"))
    b = farm.start("get", "bitstream", "cfg.seed=2", "--on", farm.spec("lab2"), "--hub", farm.at)
    until(lambda: "waiting" in b.stdout.readline())
    b.send_signal(signal.SIGINT)
    b.wait(10)
    assert len(claims(farm.hub)) == 2 and farm.builds("lab2") == []   # the other's are still there
    os.kill(a.pid, signal.SIGKILL)
    a.wait()
    go(farm, "lab1", "netlist")
    t = time.time()   # what a killed one of this checkout left isn't waited for
    get(capfd, "bitstream", "cfg.seed=2", "--on", farm.spec("lab2"), "--hub", farm.at)
    assert time.time() - t < 20 and farm.builds("lab2") == ["files", "netlist", "bitstream"]


def test_a_hub_that_goes_off_before_a_run(farm, monkeypatch, capfd):
    claim = Hub.claim

    def off(self, *args):
        farm.off("hub")
        return claim(self, *args)
    monkeypatch.setattr(Hub, "claim", off)
    (r,), err = get(capfd, "bitstream", "--on", farm.spec("lab2"), "--hub", farm.at)
    farm.on("hub")
    assert r["status"] == "fresh" and "going on without it" in err


def test_what_is_there_isnt_sent_again(farm, capfd, monkeypatch):
    get(capfd, "bitstream", "--hub", farm.at)
    sent, send = [], Hub.send
    monkeypatch.setattr(Hub, "send", lambda self, source, id, fp, names=(): sent.append(id) or send(self, source, id, fp, names))
    (r,), err = get(capfd, "bitstream", "cfg.seed=2", "--hub", farm.at)
    assert len(sent) == 1
