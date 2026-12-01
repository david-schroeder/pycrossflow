# pycrossflow

A minimal Python flow framework for hardware projects whose structure is a sparse
product of **actors × configurations × contexts × variants**. It is a more flexible successor to
pydesignflow.

There are two concepts. **Rules** say how to make a kind of artifact. **Points** say where in the
parameter space. You ask for an artifact kind at a point, or at a sweep of points. pycrossflow plans
the build graph, and all sharing between points follows from the parameters each rule actually
reads. A compiled benchmark that reads only `sw.*` is built once and shared by every CPU, cache size
and target.

- Python ≥ 3.11, standard library only. The core is about 1800 lines.
- Everything is declared in Python classes, with types. Typos fail before anything runs.
- Identity follows reads, so caching is exact. Rerunning expensive steps is a policy you
  control (`sticky`, `--stale`, `--force`).
- "Not applicable" and "infeasible" are results, not crashes, so sweeps over sparse spaces just work.

The full specification is in [SPEC.md](SPEC.md). Judgment calls are recorded in
[DECISIONS.md](DECISIONS.md).

## Install

```sh
pip install -e .          # installs the `xflow` command
pip install -e .[test]    # plus pytest; run the tests with `pytest`
```

## 5-minute tutorial

### 1. Declare the parameter space, the artifacts and the rules (2 min)

Create an empty directory with two tiny "benchmarks":

```sh
mkdir -p tut/sw && cd tut
echo 'int main() { puts("hello"); }'     > sw/hello.c
echo 'int main() { sort(); return 0; }'  > sw/sort.c
```

and a `crossflow.py`:

```python
from pathlib import Path
from pycrossflow import Flow, Group, Params, Axis, Artifact, sh

flow = Flow(resources={"cpu": 4})

# ---- the parameter space ----
@flow.config
class Cpu(Group):                      # key "cpu": selects a variant
    top: str
    icache: int = 4096

class Small(Cpu, default=True):        # cpu=small
    top = "small_core"

class Big(Cpu):                        # cpu=big
    top = "big_core"
    icache = 16384

@flow.config
class Sw(Params):                      # keys "sw.bench", "sw.flags"
    bench: str = Axis("hello", ["hello", "sort"])
    flags: str = "-O2"

# ---- artifact kinds ----
class Elf(Artifact):
    elf: Path

class Cycles(Artifact):
    cycles: int

# ---- rules ----
@flow.rule(Elf)
def compile_bench(c):
    bench, flags = c[Sw].bench, c[Sw].flags          # tracked reads
    srcs = c.files(f"sw/{bench}.c")                   # declared sources
    def run(out):
        sh(["cp", *srcs, out / "prog.elf"])           # stand-in for a compiler
        return Elf(elf=out / "prog.elf")
    return run

@flow.rule(Cycles)
def simulate(c):
    elf = c.need(Elf)                                 # dependency at the same point
    top, icache = c[Cpu].top, c[Cpu].icache
    def run(out):
        size = len(sh(["cat", elf.elf], capture=True))   # stand-in for a simulator
        return Cycles(cycles=size * 100_000 // icache + len(top))
    return run
```

A rule has two phases:

- **plan** is the function body. It is cheap. It reads config through `c`, declares deps and
  files, and returns `run`.
- **run(out)** is the expensive part. It writes into `out` and returns the artifact.

Everything `run` needs must be read during plan into local variables. Using `c` inside `run`
raises an error, which guarantees that the artifact's identity can't miss a value `run` uses.

### 2. Build, sweep, and watch the sharing (1 min)

```
$ xflow get cycles
build elf 1455266a1725 Point()
build cycles 52ca6c6de966 Point()
status  path
built   .crossflow/store/52ca6c6de966bc574779/7497a6979e4da2a8d1c8
summary: 2 built

$ xflow get cycles cpu=small,big sw.bench='*'
cpu    sw.bench  status  path
small  hello     fresh   .crossflow/store/52ca6c6de966bc574779/7497a6979e4da2a8d1c8
small  sort      built   .crossflow/store/07dffa1e3292ab6ec809/d242014117d5b1927978
big    hello     built   .crossflow/store/2e5cce0f738974a151b7/c8b1ce46d487e8d55e91
big    sort      built   .crossflow/store/da318fdf5b23332f1178/ef5bb85b7aa08361eb88
summary: 4 built, 2 fresh
```

Only one new `Elf` was built (for `sort`). `compile_bench` never reads `cpu`, so both CPUs
share it. Run the same command again and nothing is built: `summary: 0 built, 6 fresh`.

Assignment forms:

| form | meaning |
|---|---|
| `group=variant` | select a variant |
| `key=v` | set a field, parsed according to its declared type |
| `key=a,b` | sweep over values (scalar fields and group keys) |
| `key=*` | sweep over a whole domain (any group key, or an `Axis` field) |
| `key:=JSON` | one literal JSON value, never split |

Several sweeps form a cartesian product.

### 3. Mistakes fail early (30 s)

```
$ xflow get cycles cpu.icahce=1024
error: unknown key 'cpu.icahce' (did you mean 'cpu.icache'?)
```

Every requested point is validated before anything is planned or built. Unknown keys, unknown
variants, type mismatches and fields that the selected variant doesn't have are all rejected
(`target.part` with `target=sky130`).

### 4. Inspect, and see what would happen (1 min)

```
$ xflow show cycles cpu=big
rule:   crossflow.simulate
id:     2e5cce0f738974a151b7
fp:     c8b1ce46d487e8d55e91
status: fresh -> use
reads:
  cpu.top = 'big_core'
  cpu.icache = 16384
fields:
  cycles = 191
deps:
  elf 1455266a1725  fresh -> use

$ echo '// tweak' >> sw/hello.c
$ xflow get cycles cpu=small,big sw.bench=hello --dry
kind    id            status          point
elf     1455266a1725  stale -> build  Point(cpu='small', sw.bench='hello')
cycles  52ca6c6de966  stale -> build  Point(cpu='small', sw.bench='hello')
cycles  2e5cce0f7389  stale -> build  Point(cpu='big', sw.bench='hello')
```

An artifact has two hashes:

- **id** is what it *is*: the rule, its `version`, the values it read, its glob patterns and
  the ids of its deps.
- **fp** is what it was *built from*: the id, the rule's code, the contents of its files and
  the fps of its deps.

When a source file or the rule code changes, the id stays the same and the entry becomes
**stale**. Stale entries are rebuilt by default. For long steps, mark the rule `sticky=True`:
its stale entries are then reused with a warning until you pass `--stale=rebuild` or
`--force KIND`. `--stale=reuse` reuses every stale entry.

### 5. Use it from Python (30 s)

```python
import pycrossflow
flow = pycrossflow.load()                       # finds crossflow.py
from crossflow import Cycles, Big

flow.get(Cycles, {"cpu": Big}).cycles           # builds if needed
for point, r in flow.sweep(Cycles, {"sw.bench": "*", "cpu.icache": [1024, 8192]}):
    print(point, r.cycles)                      # r is a Cycles or an Outcome (.status, .reason)
nodes = flow.plan(Cycles)                       # dry run: nodes with .status and .action
```

`get`, `sweep` and `plan` take the CLI options as keyword arguments: `stale=`, `force=`, `jobs=`.

That's the core. The patterns below are all built from rules and points.

## Patterns

- **Capabilities.** Several rules can produce one kind, each selected with
  `when=<variant class>`. For example, `Simulator` from Verilator `when=Verilator` or from an
  ISS `when=Iss`. Consumers like `Cycles` are written once.
- **Contexts.** These are groups whose variants have no fields, such as `Exec`, with
  variants `Verilator` and `Iss`.
- **Presets.** `implies = {"cpu": "turvo32", "cpu.icache": 8192}` on a variant.
- **Aggregation.** An ordinary rule that `need`s many points through overrides:
  `c.need(Cycles, {"cpu.icache": s, "sw.bench": b})`.
- **Iteration.** For timing closure, seed sweeps or BMC depth: a rule whose plan loops over
  `c.value(...)`, which blocks until the artifact is built, and then decides.
- **Inapplicability.** `when=Fpga` makes `closed_bitstream` *n/a* for `target=sky130`. `run` can
  raise `Infeasible(reason)`, which is cached like a result.
- **Tool versions.** A params field, with a `@property` for the binary path. An upgrade then
  changes exactly the ids of the rules that read it.

[examples/cpu_sweep](examples/cpu_sweep) is the spec's full example (§10). It covers CPUs ×
caches × benchmarks × executors, FPGA implementation with a seed-closure loop, and an
aggregation, all with stub tools:

```sh
cd examples/cpu_sweep
xflow get cycles cpu=turvo32,picorv32 cpu.icache=1024,4096 sw.bench='*' exec=verilator,iss
xflow get closed_bitstream target=nexys_video,arty_a7 impl.directive=Explore
xflow get icache_sweep sweep.icache='[1024,2048,4096,8192]' --link results/
xflow show cycles sw.bench=coremark
```

## Reference

```
xflow get KIND [ASSIGN ...] [--dry] [--stale auto|reuse|rebuild] [--force K1,K2] [-j N] [--link DIR] [--json]
xflow show KIND [ASSIGN ...]     # id, fp, status, reads, dep tree, artifact fields, paths
xflow ls                         # groups/variants/fields, params/domains, kinds, rules, resources
xflow gc                         # keep what `latest` entries reach; delete the rest and failed/
```

Global option: `-f PATH` selects the project file. By default, `crossflow.py` is found by
walking up from the current directory.

Exit codes:

- 0: success, including results that are n/a or infeasible
- 1: a build failed or was blocked
- 2: a usage, configuration or project error (nothing was built)

Plan context `c`:

| call | effect |
|---|---|
| `c[Cls]`, `c["key"]` | tracked reads |
| `c.peek(key)` | untracked read, for execution hints only |
| `c.values(key)` | the domain of a key |
| `c.need(Kind, overrides, optional=, **groups)` | declare a dep |
| `c.value(...)` | declare a dep and block until it is built (dynamic dep) |
| `c.files(*globs)` | declare source files |
| `c.skip(reason)` | mark the request n/a |

Store layout. The default location is `.crossflow/`; set `$CROSSFLOW_STORE` to share one
between checkouts.

```
store/<id>/<fp>/    out dir: outputs, result.json (written last: completion marker), meta.json, crossflow.log
store/<id>/latest   fp of the most recent build
store/<id>/.lock    flock; builds of one id are serialized across processes
failed/<kind>-<id>-<ts>/
```

Builds happen in place, because EDA tools embed absolute paths in their outputs.
