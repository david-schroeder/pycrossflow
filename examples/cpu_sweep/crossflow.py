"""Example project: CPU x cache x benchmark x executor sweeps (spec section 10).

The rules are the ones from the spec. Stub tools in ./tools stand in for the RISC-V
compiler, Verilator, Spike and Vivado; the two lines marked EXAMPLE wire them in.
"""
import os
from pathlib import Path
from pycrossflow import Flow, Group, Params, Axis, Artifact, sh, Infeasible

HERE = Path(__file__).resolve().parent
os.environ["PATH"] = f"{HERE / 'tools'}{os.pathsep}{os.environ.get('PATH', '')}"  # EXAMPLE: stubs
XILINX = HERE / "tools/Xilinx"  # where it is installed: never part of an id.  EXAMPLE: stand-in for /opt/Xilinx

flow = Flow(resources={"cpu": 16, "vivado": 2})

# ---- configuration ---------------------------------------------------------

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
    part = "xc7a200tsbg484-1"

class ArtyA7(Fpga):
    part = "xc7a100tcsg324-1"

class Sky130(Target):
    kind = "asic"
    pdk: str = "sky130A"

@flow.config
class Exec(Group): pass
class Verilator(Exec, default=True): pass
class Iss(Exec): pass

@flow.config
class Sw(Params):
    isa: str = Axis("rv32imc", ["rv32i", "rv32imc"])
    flags: str = "-O2"
    bench: str = Axis("coremark", lambda: sorted(p.stem for p in Path("sw/bench").glob("*.c")))

@flow.config
class Impl(Params):
    directive: str = "Default"
    seed: int = 0
    max_seeds: int = 8

@flow.config
class Tools(Params):
    vivado: str = "2024.2"

    @property
    def vivado_bin(self) -> str:
        return f"Vivado/{self.vivado}/bin/vivado"   # below XILINX, so ids are the same on every machine

@flow.config
class Sweep(Params):
    icache: list[int] = [1024, 4096]

# ---- artifact kinds --------------------------------------------------------

class Filelist(Artifact):
    top: str
    files: list[Path]
    defines: dict[str, int]

class Elf(Artifact):
    elf: Path

class Simulator(Artifact):
    cmd: list[str]   # with {out} and {elf} filled in where it runs: a string keeps the path it was given
    def command(self, elf: Path) -> list[str]:
        return [a.replace("{out}", str(self.out)).replace("{elf}", str(elf)) for a in self.cmd]

class Cycles(Artifact):
    cycles: int

class Bitstream(Artifact):
    bit: Path
    wns: float

class ClosedBitstream(Artifact):
    bit: Path
    seed: int

class IcacheSweep(Artifact):
    csv: Path

# ---- rules -----------------------------------------------------------------

@flow.rule(Filelist)
def filelist(c):
    cpu = c[Cpu]
    top, rtl, icache = cpu.top, cpu.rtl, cpu.icache
    files = c.files(f"{rtl}/**/*.sv")
    return lambda out: Filelist(top=top, files=files, defines={"ICACHE_BYTES": icache})

@flow.rule(Elf)  # reads sw.* only -> shared by all cpus, caches and targets
def compile_bench(c):
    sw = c[Sw]
    isa, flags, bench = sw.isa, sw.flags, sw.bench
    srcs = c.files(f"sw/bench/{bench}.c", "sw/lib/*.c")
    def run(out):
        sh(["riscv64-unknown-elf-gcc", f"-march={isa}", "-mabi=ilp32", *flags.split(),
            *srcs, "-o", out / "prog.elf"])
        return Elf(elf=out / "prog.elf")
    return run

@flow.rule(Simulator, when=Verilator)
def verilate(c):
    fl = c.need(Filelist)
    def run(out):
        defs = [f"-D{k}={v}" for k, v in fl.defines.items()]
        sh(["verilator", "--binary", "--top-module", fl.top, *defs, *fl.files, "-Mdir", out])
        return Simulator(cmd=[f"{{out}}/V{fl.top}", "+elf={elf}"])
    return run

@flow.rule(Simulator, when=Iss)
def iss(c):
    isa = c[Sw].isa
    return lambda out: Simulator(cmd=["spike", f"--isa={isa}", "{elf}"])

@flow.rule(Cycles)
def run_bench(c):
    sim, elf = c.need(Simulator), c.need(Elf)
    def run(out):
        log = sh(sim.command(elf.elf), capture=True)
        return Cycles(cycles=int(log.rsplit("cycles=", 1)[1].split()[0]))
    return run

@flow.rule(Bitstream, when=Fpga, sticky=True, heavy=True, resources={"cpu": 8, "vivado": 1})
def implement(c):
    fl, impl = c.need(Filelist), c[Impl]
    part, directive, seed = c[Fpga].part, impl.directive, impl.seed
    vivado = XILINX / c[Tools].vivado_bin
    def run(out):
        sh([vivado, "-mode", "batch", "-source", "scripts/impl.tcl", "-tclargs",
            part, directive, str(seed), *fl.files], cwd=out)
        return Bitstream(bit=out / "top.bit", wns=float((out / "wns.txt").read_text()))
    return run

@flow.rule(ClosedBitstream, when=Fpga)  # dynamic: try seeds until timing is met
def closure(c):
    for seed in range(c[Impl].max_seeds):
        r = c.value(Bitstream, {"impl.seed": seed})
        if r.wns >= 0:
            return lambda out: ClosedBitstream(bit=r.bit, seed=seed)
    def fail(out):
        raise Infeasible("no seed met timing")
    return fail

@flow.rule(IcacheSweep)  # aggregation is just a rule with many deps
def icache_sweep(c):
    deps = {(s, b): c.need(Cycles, {"cpu.icache": s, "sw.bench": b})
            for s in c[Sweep].icache for b in c.values("sw.bench")}
    def run(out):
        rows = ["icache,bench,cycles"] + [f"{s},{b},{d.cycles}" for (s, b), d in deps.items()]
        (out / "sweep.csv").write_text("\n".join(rows))
        return IcacheSweep(csv=out / "sweep.csv")
    return run
