"""Static type checkers see the public API as declared: decorated config classes keep their
class keywords, `Axis(...)` is typed as its default, `sh(capture=True)` returns a str.

Runs pyright (what Pylance uses) and mypy when they are installed; skipped otherwise.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

SAMPLE = '''
import contextlib
from collections.abc import Iterator
from pathlib import Path
from pycrossflow import Artifact, Axis, Flow, Group, Params, rel, sh, tool_version

@contextlib.contextmanager
def hold(demand: dict[str, int], label: str) -> Iterator[None]:
    yield

flow = Flow({"cpu": 4, "board": 1}, hold=hold)

@flow.config
class Target(Group):
    kind: str

class Fpga(Target, abstract=True):
    kind = "fpga"

class Arty(Fpga, default=True, name="arty"):
    pass

Zcu104: type = Fpga.variant("zcu104", default=False)

@flow.config
class Sw(Params, name="sw"):
    isa: str = Axis("rv32imc", ["rv32i", "rv32imc"])
    n: int = Axis(1, lambda: [1, 2])

class Log(Artifact):
    text: str

@flow.rule(Log)
def log(c):
    xdc: Path = c.file("top.xdc")
    version: str = tool_version("vivado", "-version")
    def run(out: Path) -> Log:
        near: str = rel(xdc, start=out / "sim")
        return Log(text=sh(["echo", xdc, version], capture=True).strip())
    return run

@flow.action(resources={"board": 1})
def program(c):
    text: str = c.need(Log).text
    def run(work: Path) -> None:
        print(text)
    return run
'''
BAD = '''
from pycrossflow import Axis, Params

class Bad(Params):
    n: int = Axis("one", ["one"])
'''


def _check(tool, tmp_path, *files):
    if tool == "pyright":
        (tmp_path / "pyrightconfig.json").write_text(json.dumps({"extraPaths": [str(ROOT)]}))
        cmd = [shutil.which("pyright"), *map(str, files)]
        env = os.environ
    else:
        cmd = [sys.executable, "-m", "mypy", "--follow-imports=silent", "--no-incremental", *map(str, files)]
        env = {**os.environ, "MYPYPATH": str(ROOT)}
    p = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    return p.returncode, p.stdout + p.stderr


def _have(tool):
    if tool == "pyright":
        return shutil.which("pyright") is not None
    try:
        import mypy  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.mark.parametrize("tool", ["pyright", "mypy"])
def test_public_api_type_checks(tool, tmp_path):
    if not _have(tool):
        pytest.skip(f"{tool} not installed")
    (tmp_path / "good.py").write_text(SAMPLE)
    shutil.copy(ROOT / "examples/cpu_sweep/crossflow.py", tmp_path / "example.py")
    code, out = _check(tool, tmp_path, "good.py", "example.py")
    assert code == 0, out

    (tmp_path / "bad.py").write_text(BAD)     # the checker really sees our types
    code, out = _check(tool, tmp_path, "bad.py")
    if tool == "pyright":
        assert code != 0 and re.search(r'"str" is not assignable to declared type "int"', out), out
    else:
        assert code != 0 and 'variable has type "int"' in out, out
