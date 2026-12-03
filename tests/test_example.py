"""M6 acceptance: the example project driven through the real `xflow` command line."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FIRST = ["get", "cycles", "cpu=turvo32,picorv32", "cpu.icache=1024,4096", "sw.bench=*",
         "exec=verilator,iss"]


@pytest.fixture
def xflow(tmp_path):
    d = tmp_path / "cpu_sweep"
    shutil.copytree(REPO / "examples/cpu_sweep", d,
                    ignore=shutil.ignore_patterns(".crossflow", "results", "__pycache__"))
    log = tmp_path / "stub.log"
    env = {**os.environ, "PYTHONPATH": str(REPO), "STUB_LOG": str(log)}
    env.pop("CROSSFLOW_STORE", None)

    def run(*args, cwd=d):
        p = subprocess.run([sys.executable, "-m", "pycrossflow.cli", *args], cwd=cwd, env=env,
                           capture_output=True, text=True, timeout=120)
        tools = log.read_text().split("\n") if log.exists() else []
        if log.exists():
            log.unlink()
        return p, [t.split()[0] for t in tools if t]
    return run, d


def test_acceptance(xflow):
    run, d = xflow
    p, tools = run(*FIRST)
    assert p.returncode == 0, p.stderr
    assert len(p.stdout.strip().splitlines()) == 1 + 24
    assert tools.count("gcc") == 3                       # each Elf once per benchmark
    assert tools.count("verilator") == 4 and tools.count("spike") == 3
    p, tools = run(*FIRST, cwd=d / "sw")                  # found by walking up; no work
    assert p.returncode == 0 and tools == [] and "0 built, 27 fresh" in p.stderr
    p, tools = run("get", "cycles", "cpu.icahce=2048")
    assert p.returncode == 2 and tools == [] and "build " not in p.stderr
    assert "unknown key 'cpu.icahce' (did you mean 'cpu.icache'" in p.stderr


def test_other_spec_commands(xflow):
    run, d = xflow
    p, tools = run("get", "closed_bitstream", "target=nexys_video,arty_a7", "impl.directive=Explore", "--dry")
    assert p.returncode == 0 and tools == [] and "pending" in p.stdout
    p, tools = run("get", "icache_sweep", "sweep.icache=[1024,2048,4096,8192]", "--link", "results/")
    assert p.returncode == 0, p.stderr
    rows = (d / "results/icache_sweep/sweep.csv").read_text().splitlines()
    assert len(rows) == 1 + 4 * 3 and tools.count("gcc") == 3
    p, tools = run("show", "cycles", "sw.bench=coremark")
    assert p.returncode == 0 and re.search(r"status\s+fresh -> use", p.stdout) and tools == []
    p, tools = run("get", "closed_bitstream", "target=sky130")
    assert p.returncode == 0 and "n/a" in p.stdout
