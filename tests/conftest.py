"""Shared fixtures: a small in-process project mirroring spec §10 with Python stub runs."""
import collections
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pycrossflow import Artifact, Axis, Flow, Group, Infeasible, Params
from pycrossflow.engine import Engine


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("CROSSFLOW_STORE", raising=False)
    monkeypatch.chdir(tmp_path)


def make_project(root: Path, *, wns_ok_from: int = 3):
    """Build a flow rooted at `root`. Run functions count invocations in `ns.calls`."""
    (root / "rtl/turvo32").mkdir(parents=True, exist_ok=True)
    (root / "rtl/picorv32").mkdir(parents=True, exist_ok=True)
    (root / "sw/bench").mkdir(parents=True, exist_ok=True)
    (root / "rtl/turvo32/core.sv").write_text("module turvo32_top; endmodule\n")
    (root / "rtl/picorv32/picorv32.sv").write_text("module picorv32; endmodule\n")
    for b in ("coremark", "dhry"):
        (root / f"sw/bench/{b}.c").write_text(f"int main() {{ return {len(b)}; }}\n")

    calls = collections.Counter()
    lock = threading.Lock()

    def count(name):
        with lock:
            calls[name] += 1

    flow = Flow(resources={"cpu": 4, "vivado": 2})
    flow.root = root

    @flow.config
    class Cpu(Group):
        top: str
        rtl: str
        icache: int = 4096

    class Turvo32(Cpu, default=True):
        top = "turvo32_top"
        rtl = "rtl/turvo32"

    class PicoRV32(Cpu, name="picorv32"):
        top = "picorv32"
        rtl = "rtl/picorv32"
        icache = 0

    @flow.config
    class Target(Group):
        kind: str

    class Fpga(Target, abstract=True):
        kind = "fpga"
        part: str

    class NexysVideo(Fpga, default=True):
        part = "xc7a200t"

    class ArtyA7(Fpga):
        part = "xc7a100t"

    class Sky130(Target):
        kind = "asic"

    @flow.config
    class Exec(Group):
        pass

    class Verilator(Exec, default=True):
        pass

    class Iss(Exec):
        pass

    @flow.config
    class Sw(Params):
        isa: str = Axis("rv32imc", ["rv32i", "rv32imc"])
        flags: str = "-O2"
        bench: str = Axis("coremark", lambda: sorted(p.stem for p in (root / "sw/bench").glob("*.c")))

    @flow.config
    class Impl(Params):
        seed: int = 0
        max_seeds: int = 8

    @flow.config
    class Tools(Params):
        vivado: str = "2024.2"

        @property
        def vivado_bin(self) -> str:
            return f"/opt/vivado/{self.vivado}/bin/vivado"

    class Filelist(Artifact):
        top: str
        files: list[Path]
        defines: dict[str, int]

    class Elf(Artifact):
        elf: Path

    class Simulator(Artifact):
        cmd: list[str]

        def command(self, elf: Path) -> list[str]:
            return [a.replace("{elf}", str(elf)) for a in self.cmd]

    class Cycles(Artifact):
        cycles: int

    class Bitstream(Artifact):
        bit: Path
        wns: float

    class ClosedBitstream(Artifact):
        bit: Path
        seed: int

    @flow.rule(Filelist)
    def filelist(c):
        cpu = c[Cpu]
        top, rtl, icache = cpu.top, cpu.rtl, cpu.icache
        files = c.files(f"{rtl}/**/*.sv")

        def run(out):
            count("filelist")
            return Filelist(top=top, files=files, defines={"ICACHE_BYTES": icache})
        return run

    @flow.rule(Elf)
    def compile_bench(c):
        sw = c[Sw]
        isa, flags, bench = sw.isa, sw.flags, sw.bench
        srcs = c.files(f"sw/bench/{bench}.c")

        def run(out):
            count("elf")
            (out / "prog.elf").write_text(f"{isa} {flags} {bench} " + srcs[0].read_text())
            return Elf(elf=out / "prog.elf")
        return run

    @flow.rule(Simulator, when=Verilator)
    def verilate(c):
        fl = c.need(Filelist)

        def run(out):
            count("verilate")
            return Simulator(cmd=[f"V{fl.top}", f"icache={fl.defines['ICACHE_BYTES']}", "{elf}"])
        return run

    @flow.rule(Simulator, when=Iss)
    def iss(c):
        isa = c[Sw].isa

        def run(out):
            count("iss")
            return Simulator(cmd=["spike", f"--isa={isa}", "{elf}"])
        return run

    @flow.rule(Cycles)
    def run_bench(c):
        sim, elf = c.need(Simulator), c.need(Elf)

        def run(out):
            count("cycles")
            cmd = sim.command(elf.elf)
            return Cycles(cycles=len(" ".join(cmd)) + len(elf.elf.read_text()))
        return run

    @flow.rule(Bitstream, when=Fpga, sticky=True, resources={"cpu": 2, "vivado": 1})
    def implement(c):
        fl = c.need(Filelist)
        part, seed, vivado = c[Fpga].part, c["impl.seed"], c[Tools].vivado_bin

        def run(out):
            count("bitstream")
            (out / "top.bit").write_text(f"{part} {seed} {vivado} {fl.top}")
            return Bitstream(bit=out / "top.bit", wns=-0.1 * (wns_ok_from - seed))
        return run

    @flow.rule(ClosedBitstream, when=Fpga)
    def closure(c):
        for seed in range(c[Impl].max_seeds):
            r = c.value(Bitstream, {"impl.seed": seed})
            if r.wns >= 0:
                return lambda out: ClosedBitstream(bit=r.bit, seed=seed)

        def fail(out):
            count("closure_fail")
            raise Infeasible("no seed met timing")
        return fail

    ns = SimpleNamespace(**{k: v for k, v in locals().items() if isinstance(v, type)})
    ns.calls, ns.flow = calls, flow
    return flow, ns


@pytest.fixture
def proj(tmp_path):
    return make_project(tmp_path)


def plan(flow, kind, **assign):
    """Plan one (kind, point) in a fresh engine and return the node."""
    s = flow.schema()
    p = s.point({k.replace("__", "."): v for k, v in assign.items()})
    return Engine(flow).plan(kind, p)
