"""v0.3 M1: tool output goes to the job log and never into results; interrupts."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pycrossflow import job_log, logged

SRC = str(Path(__file__).resolve().parents[1])

NOTCL_PROJECT = '''
import threading
from pycrossflow import Flow, Params, Artifact, logged
from notcl import TclTool

class Tclsh(TclTool):
    def cmdline(self):
        return logged(["tclsh", self.script_name()])   # tool output -> this job's crossflow.log

flow = Flow(resources={"cpu": 4, "tcl": 3})

@flow.config
class P(Params):
    n: int = 0

class Res(Artifact):
    pwd: str

@flow.rule(Res, resources={"cpu": 1, "tcl": 1})
def res(c):
    n = c["p.n"]
    def run(out):
        print(f"python print from job {n}")              # Python output: to the job's log
        with Tclsh(cwd=out) as t:
            t.puts(f"hello from session {n}")
            t.after(300)
            pwd = str(t.pwd())
        return Res(pwd=pwd)
    return run
'''

PROJECT = '''
import time
from pycrossflow import Flow, Params, Artifact, sh

flow = Flow()

@flow.config
class P(Params):
    mode: str = "ok"

class R(Artifact):
    x: int

@flow.rule(R)
def r(c):
    mode = c["p.mode"]
    def run(out):
        if mode == "fail":
            sh(["sh", "-c", "echo compiling; echo 'detail: undefined symbol foo'; exit 3"])
        if mode == "sleep":
            sh(["sleep", "30"])
        return R(x=1)
    return run
'''


def xflow(cwd, *args, **kw):
    env = {**os.environ, "PYTHONPATH": SRC}
    env.pop("CROSSFLOW_STORE", None)
    return subprocess.run([sys.executable, "-m", "pycrossflow.cli", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=60, **kw)


def test_logged_and_job_log_outside_a_job():
    assert job_log() is None
    assert logged(["vivado", Path("x.tcl")]) == ["vivado", "x.tcl"]


def test_notcl_sessions_log_to_their_jobs_and_json_stays_clean(tmp_path):
    pytest.importorskip("notcl")
    if not shutil.which("tclsh"):
        pytest.skip("tclsh not installed")
    (tmp_path / "crossflow.py").write_text(NOTCL_PROJECT)
    t0 = time.time()
    p = xflow(tmp_path, "get", "res", "p.n=1,2,3", "--json")
    assert p.returncode == 0, p.stderr
    rows = json.loads(p.stdout)                                   # parses: nothing leaked
    assert [r["status"] for r in rows] == ["built"] * 3
    assert time.time() - t0 < 3 * 0.3 + 2                         # sessions ran in parallel
    for r in rows:
        n = r["point"]["p.n"]
        log = (Path(r["path"]) / "crossflow.log").read_text()
        assert f"hello from session {n}" in log and "puts" in log  # tool output and notcl echo
        assert f"hello from session {n % 3 + 1}" not in log        # only its own session
        assert f"python print from job {n}\n" in log               # and what Python prints
        assert r["fields"]["pwd"] == r["path"]                     # the session ran in out/
    assert "hello from session" not in p.stderr                    # terminal: progress only
    assert "python print" not in p.stderr


def test_failure_shows_log_tail(tmp_path):
    (tmp_path / "crossflow.py").write_text(PROJECT)
    p = xflow(tmp_path, "get", "r", "p.mode=fail")
    assert p.returncode == 1
    assert "FAILED r" in p.stderr and "| detail: undefined symbol foo" in p.stderr
    assert any(l.startswith("  | ") and "CommandFailed: exit code 3" in l for l in p.stderr.splitlines())


def test_ctrl_c_exits_130_without_traceback(tmp_path):
    (tmp_path / "crossflow.py").write_text(PROJECT)
    env = {**os.environ, "PYTHONPATH": SRC}
    proc = subprocess.Popen([sys.executable, "-m", "pycrossflow.cli", "get", "r", "p.mode=sleep"],
                            cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    store = tmp_path / "build/store"
    for _ in range(100):                                           # wait until the job runs
        if list(store.glob("*/*/crossflow.log")):
            break
        time.sleep(0.05)
    time.sleep(0.3)
    os.killpg(proc.pid, signal.SIGINT)                             # what Ctrl+C sends
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 130, err
    assert "\nTraceback" not in err and "interrupted; unfinished builds" in err   # (the job's log may be quoted)
    p = xflow(tmp_path, "get", "r", "p.mode=sleep", "--dry")
    assert "missing -> build" in p.stdout
