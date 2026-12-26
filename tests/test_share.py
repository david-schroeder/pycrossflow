"""Results from other machines and builds on them (SPEC 8). The machines are folders, reached through
a stand-in for `ssh`; with XFLOW_TEST_SSH=DIR, through DIR/ssh, a real one (see CONTRIBUTING)."""
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pycrossflow.cli import main
from pycrossflow.share.place import Place
from pycrossflow.share.source import Source
from pycrossflow.store import Store

REPO = Path(__file__).parents[1]
REAL = os.environ.get("XFLOW_TEST_SSH")

PROJECT = '''
import os, time
from pathlib import Path
from pycrossflow import Artifact, Flow, Infeasible, Params, rel

flow = Flow()

@flow.config
class Cfg(Params):
    width: int = 8
    seed: int = 1

class Files(Artifact):
    list: Path

class Netlist(Artifact):
    path: Path
    note: str

class Bitstream(Artifact):
    bit: Path
    slack: int

class Best(Artifact):
    seed: int

def built(kind):
    with open("builds.txt", "a") as f:
        f.write(kind + "\\n")
    print("making", kind)
    while Path("hold-" + kind).exists():
        time.sleep(0.02)

@flow.rule(Files)
def files(c):
    src, w = c.files("rtl/*.sv"), c[Cfg].width
    def run(out):
        built("files")
        (out / "all.f").write_text("".join(f"{rel(p)}\\n" for p in src) + f"# {w}\\n")
        return Files(list=out / "all.f")
    return run

@flow.rule(Netlist, heavy=True, sticky=True)
def synth(c):
    f = c.need(Files)
    def run(out):
        built("netlist")
        (out / "net.v").write_text(f"// {rel(f.list)}\\n" + f.list.read_text())
        return Netlist(path=out / "net.v", note="NOTE")
    return run

@flow.rule(Bitstream, heavy=True)
def impl(c):
    n, seed = c.need(Netlist), c[Cfg].seed
    def run(out):
        built("bitstream")
        if seed == 7:
            raise Infeasible("seven")
        if seed == 8:
            raise ValueError("eight")
        (out / "top.bit").write_text(f"{seed} {n.path.read_text().partition(chr(10))[2]} {os.urandom(8).hex()}")
        return Bitstream(bit=out / "top.bit", slack=seed - 3)
    return run

@flow.rule(Best)
def best(c):
    for seed in range(1, 5):
        if c.value(Bitstream, {"cfg.seed": seed}).slack >= 0:
            return lambda out: built("best") or Best(seed=seed)
    raise Infeasible("none")

@flow.action
def program(c):
    b = c.need(Bitstream)
    def run(work):
        Path("programmed").write_bytes(b.bit.read_bytes())
    return run
'''

SSH = '''#!/bin/sh
# A stand-in for ssh: runs the command in the folder of the "machine", with a login's environment only.
while case "$1" in -o*) true;; *) false;; esac; do shift; done
if [ -e "$LAB/off-$1" ] || ! cd "$LAB/$1" 2>/dev/null; then
    echo "ssh: connect to host $1 port 22: Connection refused" >&2; exit 255
fi
echo $$ >> "$LAB/ssh-$1"
exec 3<&0
env -i HOME="$PWD" SHELL=/bin/sh PATH="$LAB/bin:/usr/bin:/bin" setsid sh -c "$2" <&3 &
trap "kill -- -$!; echo 'Connection closed by remote host' >&2; exit 255" TERM
wait $!
'''


class Lab:
    """Machines `here`, `lab1` and `lab2`, each with a checkout in its home directory's work/soc."""

    def __init__(self, root: Path, monkeypatch):
        self.root, self.here = root, root / "here/work/soc"
        for m in ("here", "lab1", "lab2"):
            (self[m] / "rtl").mkdir(parents=True)
            (self[m] / "rtl/a.sv").write_text("module a; endmodule\n")
            (self[m] / "crossflow.py").write_text(PROJECT)
        (root / "bin").mkdir()
        for name, text in (("ssh", SSH), ("python3", f'#!/bin/sh\nexec {sys.executable} "$@"\n')):
            (root / "bin" / name).write_text(text)
            (root / "bin" / name).chmod(0o755)
        self.env = {"LAB": str(root), "HOME": str(root / "here"), "XFLOW_SHELL": f"env PYTHONPATH={REPO} XFLOW_QUEUE=build/queue",
                    "PATH": f"{REAL or root / 'bin'}:{os.environ['PATH']}", "PYTHONPATH": str(REPO)}
        for k, v in self.env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.chdir(self.here)
        monkeypatch.setattr(Source, "poll", 0.1)

    def __getitem__(self, machine: str) -> Path:
        return self.root / machine / "work/soc"

    def spec(self, *machines: str) -> str:
        return ",".join(f"{m}:{self[m]}" if REAL else m for m in machines)

    def builds(self, machine: str) -> list[str]:
        f = self[machine] / "builds.txt"
        return f.read_text().split() if f.exists() else []

    def at(self, machine: str, *args: str, ok: bool = True) -> str:
        """Run xflow on `machine` itself."""
        r = subprocess.run([sys.executable, "-m", "pycrossflow.cli", *args], cwd=self[machine], capture_output=True, text=True)
        assert (r.returncode == 0) == ok, r.stdout + r.stderr
        return r.stdout + r.stderr

    def start(self, *args: str) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-c", "import sys; from pycrossflow.share.source import Source; "
                                 "Source.poll = 0.1; from pycrossflow.cli import main; sys.exit(main())", *args],
                                cwd=self.here, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def off(self, machine: str) -> None:
        """Take `machine` off the network."""
        if REAL:
            subprocess.run([f"{REAL}/off", machine], check=True)
            return
        (self.root / f"off-{machine}").touch()
        self.drop(machine)

    def on(self, machine: str) -> None:
        if REAL:
            subprocess.run([f"{REAL}/on", machine], check=True)
        else:
            (self.root / f"off-{machine}").unlink()

    def drop(self, machine: str) -> None:
        """Break its connections."""
        if REAL:
            subprocess.run([f"{REAL}/drop", machine], check=True)
            return
        f = self.root / f"ssh-{machine}"
        for pid in f.read_text().split() if f.exists() else []:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGTERM)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return Lab(tmp_path, monkeypatch)


def until(cond, what="condition", timeout=20):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end, f"timed out: {what}"
        time.sleep(0.02)


def get(capfd, *args, code=0):
    """Run `xflow get ...` here; its output, and the resulting paths and fields."""
    assert main(["get", *args, "--json"]) == code
    out, err = capfd.readouterr()
    return json.loads(out), err


# ---- results that are there ------------------------------------------------------------

def test_a_heavy_result_is_fetched_and_its_inputs_are_not_built(lab, capfd):
    lab.at("lab2", "get", "bitstream")
    (there,) = json.loads(lab.at("lab2", "get", "bitstream", "--json").rpartition("summary")[0])
    (r,), err = get(capfd, "bitstream", "--workers", lab.spec("nobody", "lab1", "lab2") if not REAL else lab.spec("lab1", "lab2"))
    assert r["status"] == "fresh" and "fetched bitstream" in err and "from lab2" in err
    assert Path(r["fields"]["bit"]).read_bytes() == Path(there["fields"]["bit"]).read_bytes()
    assert Path(r["fields"]["bit"]).is_relative_to(lab.here) and lab.builds("here") == []
    if not REAL:
        assert err.count("nobody: ssh: connect to host nobody port 22: Connection refused; going on without it") == 1
    (again,), err = get(capfd, "bitstream")   # and stays, like any other
    assert again == r and "fetched" not in err


def test_a_fetched_result_brings_the_entries_its_files_name(lab, capfd):
    lab.at("lab1", "get", "netlist")
    (r,), err = get(capfd, "netlist", "--workers", lab.spec("lab1"))
    net = Path(r["fields"]["path"])
    first = net.read_text().splitlines()[0].removeprefix("// ")
    assert (net.parent / first).read_text().startswith("../") and lab.builds("here") == []


def test_what_nobody_has_is_built_here(lab, capfd):
    lab.at("lab1", "get", "netlist")   # but not the bitstream
    (r,), err = get(capfd, "bitstream", "--workers", lab.spec("lab1", "lab2"))
    assert r["status"] == "built" and "fetched netlist" in err and lab.builds("here") == ["bitstream"]


def test_only_the_exact_result_counts(lab, capfd):
    (lab["lab1"] / "rtl/a.sv").write_text("module older; endmodule\n")
    lab.at("lab1", "get", "netlist")
    (r,), err = get(capfd, "netlist", "--workers", lab.spec("lab1"))
    assert r["status"] == "built" and "fetched" not in err


def test_an_exact_result_elsewhere_goes_before_an_old_one_here(lab, capfd):
    lab.at("here", "get", "bitstream")
    for m in ("here", "lab1"):
        (lab[m] / "rtl/a.sv").write_text("module newer; endmodule\n")
    lab.at("lab1", "get", "netlist")
    (r,), err = get(capfd, "netlist", "--workers", lab.spec("lab1"))   # sticky: reused if lab1 didn't have it
    assert "fetched netlist" in err and "newer" not in err and r["status"] == "fresh"


def test_a_result_that_is_being_built_elsewhere_is_waited_for(lab, capfd):
    (lab["lab1"] / "hold-netlist").touch()
    t = threading.Thread(target=lab.at, args=("lab1", "get", "netlist"))
    t.start()
    until(lambda: "netlist" in lab.builds("lab1"))
    threading.Timer(0.5, (lab["lab1"] / "hold-netlist").unlink).start()
    (r,), err = get(capfd, "netlist", "--workers", lab.spec("lab1"))
    t.join()
    assert "being built on lab1; waiting for it" in err and "fetched netlist" in err
    assert "netlist" not in lab.builds("here")


def test_a_build_that_fails_elsewhere_is_done_here(lab, capfd):
    (lab["lab1"] / "hold-netlist").touch()
    p = subprocess.Popen([sys.executable, "-m", "pycrossflow.cli", "get", "netlist"], cwd=lab["lab1"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    until(lambda: "netlist" in lab.builds("lab1"))
    threading.Timer(0.5, p.kill).start()
    (r,), err = get(capfd, "netlist", "--workers", lab.spec("lab1"))
    p.wait()
    assert "lab1 didn't finish it" in err and r["status"] == "built"


def test_a_sweep_asks_once(lab, capfd):
    lab.at("lab1", "get", "bitstream", "cfg.seed=1,2,3,4,5,6")
    rows, err = get(capfd, "bitstream", "cfg.seed=1,2,3,4,5,6,9", "--workers", lab.spec("lab1"))
    assert [r["status"] for r in rows] == ["fresh"] * 6 + ["built"] and err.count("fetched bitstream") == 6
    if not REAL:   # reach, one question for the bitstreams (or two), 6 copies, the netlist: question and copy
        assert len((lab.root / "ssh-lab1").read_text().split()) <= 11


def test_paths_of_the_other_machine_are_pointed_out(lab, capfd):
    for m in ("here", "lab1"):
        f = lab[m] / "crossflow.py"
        f.write_text(f.read_text().replace('note="NOTE"', 'note=os.path.abspath("nothing/here")'))
    lab.at("lab1", "get", "netlist")
    _, err = get(capfd, "netlist", "--workers", lab.spec("lab1"))
    assert f"such as {lab['lab1']}/nothing/here" in err and "in field note" in err


def test_a_copy_that_breaks_off_leaves_nothing_and_is_tried_again(lab, capfd, monkeypatch):
    lab.at("lab1", "get", "bitstream")
    command, broken = Place.command, []

    def flaky(self, script, login=False):
        if "tar -c" in script and not broken:
            broken.append(1)
            script = script.replace("exec tar", "tar") + " | head -c 1500; exit 255"
        return command(self, script, login)
    monkeypatch.setattr(Place, "command", flaky)
    (r,), err = get(capfd, "bitstream", "--workers", lab.spec("lab1"))
    assert "the connection broke; trying again" in err and "fetched bitstream" in err and lab.builds("here") == []
    d = Path(r["path"]).parent
    assert sorted(p.name for p in d.iterdir()) == [".lock", Path(r["path"]).name, "latest"]


# ---- building there --------------------------------------------------------------------

def test_on_builds_everything_there(lab, capfd):
    (r,), err = get(capfd, "bitstream", "--on", lab.spec("lab1"))
    assert lab.builds("lab1") == ["files", "netlist", "bitstream"] and lab.builds("here") == []
    assert r["status"] == "fresh" and "1 module a" not in err and "lab1: build bitstream" in err
    (again,), err = get(capfd, "bitstream", "--on", lab.spec("lab1"))
    assert again == r and "lab1" not in err


def test_on_uses_the_heavy_inputs_that_are_here_or_on_another_worker(lab, capfd):
    lab.at("here", "get", "netlist")
    _, err = get(capfd, "bitstream", "--on", lab.spec("lab1"))
    assert "sending netlist" in err and lab.builds("lab1") == ["bitstream"]
    lab.at("lab2", "get", "netlist", "cfg.width=9")
    _, err = get(capfd, "bitstream", "cfg.width=9", "--on", lab.spec("lab1"), "--workers", lab.spec("lab2"))
    assert "fetched netlist" in err and "from lab2" in err and "sending netlist" in err
    assert lab.builds("lab1") == ["bitstream"] * 2


@pytest.mark.parametrize("change, says", [
    (("rtl/a.sv", None, "module b; endmodule\n"), "files: file rtl/a.sv differs"),
    (("rtl/b.sv", None, "module b; endmodule\n"), "files: file rtl/b.sv is only there"),
    (("crossflow.py", "width: int = 8", "width: int = 9"), "files: parameter cfg.width differs: 8 here, 9 there"),
    (("crossflow.py", 'built("netlist")', 'built("netlist2")'), "netlist: the code of rule synth differs"),
    (("crossflow.py", "n, seed = c.need(Netlist)", "c.need(Files); n, seed = c.need(Netlist)"), "bitstream: "),
])
def test_on_refuses_other_sources(lab, capfd, change, says):
    file, old, new = change
    f = lab["lab1"] / file
    f.write_text(f.read_text().replace(old, new) if old else new)
    assert main(["get", "bitstream", "--on", lab.spec("lab1")]) == 2
    err = capfd.readouterr().err
    assert "lab1 would build something else: " + says in err
    assert lab.builds("lab1") == lab.builds("here") == []


def test_on_with_results_that_plans_read(lab, capfd):
    (r,), err = get(capfd, "best", "--on", lab.spec("lab1"))
    assert r["fields"]["seed"] == 3 and lab.builds("here") == []
    assert lab.builds("lab1").count("bitstream") == 3 and lab.builds("lab1").count("netlist") == 1


def test_on_gets_the_results_its_plans_read(lab, capfd):
    lab.at("here", "get", "bitstream", "cfg.seed=1,2,3")
    (r,), err = get(capfd, "best", "--on", lab.spec("lab1"))
    assert r["fields"]["seed"] == 3 and lab.builds("lab1") == ["best"] and err.count("sending bitstream") == 3


def test_on_builds_on_the_old_results_that_this_machine_reuses(lab, capfd):
    lab.at("here", "get", "netlist")
    for m in ("here", "lab1"):
        (lab[m] / "rtl/a.sv").write_text("module newer; endmodule\n")
    lab.at("lab1", "get", "files")
    (r,), err = get(capfd, "bitstream", "--on", lab.spec("lab1"))
    assert "reusing stale netlist" in err and "module newer" not in Path(r["fields"]["bit"]).read_text()
    assert lab.builds("lab1") == ["files", "bitstream"]
    (again,), _ = get(capfd, "bitstream")
    assert again == r


def test_on_rebuilds_what_it_is_told_to(lab, capfd):
    (a,), _ = get(capfd, "bitstream", "--on", lab.spec("lab1"))
    old = Path(a["fields"]["bit"]).read_text()
    (b,), _ = get(capfd, "bitstream", "--on", lab.spec("lab1"), "--rebuild", "bitstream")
    assert lab.builds("lab1") == ["files", "netlist", "bitstream", "bitstream"]
    assert Path(b["fields"]["bit"]).read_text() != old


def test_what_goes_wrong_there_is_told_here(lab, capfd):
    rows, err = get(capfd, "bitstream", "cfg.seed=1,7,8", "--on", lab.spec("lab1"), code=1)
    assert [r["status"] for r in rows] == ["fresh", "infeasible", "failed"]
    assert rows[1]["reason"] == "seven" and rows[2]["reason"].startswith("on lab1: ValueError: eight (see ")
    assert lab.builds("here") == []


def test_a_machine_that_is_off(lab, capfd):
    lab.off("lab1")
    try:
        assert main(["get", "bitstream", "--on", lab.spec("lab1")]) == 2
        assert "lab1 can't be reached" in capfd.readouterr().err and lab.builds("here") == []
    finally:
        lab.on("lab1")


def test_dry_tells_where_things_would_come_from(lab, capfd):
    lab.at("lab2", "get", "netlist")
    assert main(["get", "bitstream", "--dry", "--workers", lab.spec("lab1", "lab2")]) == 0
    err = capfd.readouterr().err
    assert "netlist" in err and "would be fetched from lab2" in err
    assert main(["get", "bitstream", "--dry", "--on", lab.spec("lab1")]) == 0
    assert "lab1: would build bitstream" in capfd.readouterr().err
    assert not (lab.here / "build/store").exists() and lab.builds("lab1") == []


def test_an_action_runs_here_with_what_was_built_there(lab, capfd):
    assert main(["do", "program", "--on", lab.spec("lab1")]) == 0
    assert (lab.here / "programmed").exists() and lab.builds("here") == []


# ---- runs that go on -------------------------------------------------------------------

def test_a_lost_connection_does_not_end_the_run(lab):
    (lab["lab1"] / "hold-netlist").touch()
    p = lab.start("get", "bitstream", "--on", lab.spec("lab1"))
    until(lambda: "netlist" in lab.builds("lab1"))
    lab.off("lab1")
    time.sleep(0.5)
    lab.on("lab1")
    (lab["lab1"] / "hold-netlist").unlink()
    out = p.communicate(timeout=30)[0]
    assert p.returncode == 0 and "lost the connection" in out and "fetched bitstream" in out, out
    assert lab.builds("lab1") == ["files", "netlist", "bitstream"] and out.count("lab1: build netlist") == 1


def test_a_connection_that_breaks_before_the_run_starts(lab, capfd, monkeypatch):
    follow, broken = Place.follow, []

    def flaky(self, request):
        if not broken:
            broken.append(1)
            return subprocess.Popen(["sh", "-c", "exit 255"], stdout=subprocess.PIPE)
        return follow(self, request)
    monkeypatch.setattr(Place, "follow", flaky)
    (r,), err = get(capfd, "bitstream", "--on", lab.spec("lab1"))
    assert "lab1: lost the connection\n" in err and lab.builds("lab1") == ["files", "netlist", "bitstream"]


def test_ctrl_c_while_waiting_for_another_machine(lab):
    (lab["lab2"] / "hold-netlist").touch()
    other = subprocess.Popen([sys.executable, "-m", "pycrossflow.cli", "get", "netlist"], cwd=lab["lab2"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    until(lambda: "netlist" in lab.builds("lab2"))
    p = lab.start("get", "netlist", "--on", lab.spec("lab1"), "--workers", lab.spec("lab2"))
    assert "being built on lab2" in p.stdout.readline()
    p.send_signal(signal.SIGINT)
    try:
        p.communicate(timeout=5)
        assert p.returncode == 130 and lab.builds("lab1") == []
    finally:
        other.kill()
        other.wait()


def test_a_project_file_given_by_its_path(lab, capfd):
    for m in ("here", "lab1"):
        (lab[m] / "crossflow.py").rename(lab[m] / "chip.py")
    os.chdir("rtl")
    (r,), err = get(capfd, "bitstream", "-f", "../chip.py", "--on", lab.spec("lab1"))
    assert lab.builds("lab1") == ["files", "netlist", "bitstream"]


def test_ctrl_c_stops_the_run_there(lab):
    (lab["lab1"] / "hold-netlist").touch()
    p = lab.start("get", "bitstream", "--on", lab.spec("lab1"))
    until(lambda: "netlist" in lab.builds("lab1"))
    p.send_signal(signal.SIGINT)
    out = p.communicate(timeout=30)[0]
    assert p.returncode == 130 and "stopping the run on lab1" in out
    with Store(lab["lab1"]).in_use(by_gc=True):   # nothing uses it any more
        pass
    (lab["lab1"] / "hold-netlist").unlink()
    assert "bitstream" not in lab.builds("lab1")


def test_leaving_a_run_and_coming_back(lab, capfd):
    (lab["lab1"] / "hold-netlist").touch()
    (r,), err = get(capfd, "bitstream", "--on", lab.spec("lab1"), "--detach")
    assert r["status"] == "pending" and "lab1: started" in err
    until(lambda: "netlist" in lab.builds("lab1"))
    p = lab.start("get", "bitstream", "--on", lab.spec("lab1"))   # shows it from the start
    assert "lab1: build files" in p.stdout.readline()
    (lab["lab1"] / "hold-netlist").unlink()
    out = p.communicate(timeout=30)[0]
    assert p.returncode == 0 and "fetched bitstream" in out
    assert lab.builds("lab1") == ["files", "netlist", "bitstream"]


def test_two_that_want_the_same_share_one_build(lab):
    ps = [lab.start("get", "bitstream", f"cfg.seed={s}", "--on", lab.spec("lab1")) for s in ("1", "1", "1,2")]
    for p in ps:
        out = p.communicate(timeout=60)[0]
        assert p.returncode == 0, out
    assert sorted(lab.builds("lab1")) == ["bitstream", "bitstream", "files", "netlist"]


# ---- projects on one machine -----------------------------------------------------------

def test_nothing_of_this_is_loaded_unless_asked_for(lab):
    code = "import sys; from pycrossflow.cli import main; main(['get', 'netlist']); print([m for m in sys.modules if 'share' in m])"
    out = subprocess.run([sys.executable, "-c", code], cwd=lab.here, capture_output=True, text=True).stdout
    assert out.endswith("[]\n")


def test_the_core_stays_small():
    core = [REPO / "pycrossflow" / f"{m}.py" for m in ("__init__", "config", "engine", "flow", "helpers", "rules", "store")]
    assert sum(len(p.read_text().splitlines()) for p in core) <= 2300   # SPEC 13
