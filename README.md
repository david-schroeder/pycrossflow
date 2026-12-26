# pycrossflow

A minimal Python flow framework for hardware projects whose structure is a sparse
product of **actors × configurations × contexts × variants**. It is a more flexible successor to
pydesignflow.

There are two concepts. **Rules** say how to make a kind of artifact. **Points** say where in the
parameter space. You ask for an artifact kind at a point, or at a sweep of points. pycrossflow plans
the build graph, and all sharing between points follows from the parameters each rule actually
reads. A compiled benchmark that reads only `sw.*` is built once and shared by every CPU, cache size
and target.

- Python ≥ 3.11, standard library only. The core is about 2,300 lines.
- Everything is declared in Python classes, with types. Typos fail before anything runs.
- Identity follows reads, so caching is exact. Rerunning expensive steps is a policy you
  control (`sticky`, `--stale`, `--rebuild`).
- "Not applicable" and "infeasible" are results, not crashes, so sweeps over sparse spaces just work.

The full specification is in [SPEC.md](SPEC.md). Judgment calls are recorded in
[DECISIONS.md](DECISIONS.md).

## Install

```sh
pip install -e .          # installs the `xflow` command
pip install -e .[test]    # plus pytest and notcl; run the tests with `pytest`
pip install -e .[typecheck]   # plus pyright and mypy, so the tests also type-check the API
```

pycrossflow ships type information (`py.typed`), so pyright, Pylance and mypy check projects
against it. Default editable installs hide the package from mypy; install with
`--config-settings editable_mode=compat` if you use mypy on a checkout.

If you run Python from the directory that *contains* this checkout (so that `pycrossflow/`,
the checkout, is in the working directory), a default editable install can import the checkout
directory instead of the package. `pip install -e . --config-settings editable_mode=compat`
avoids that.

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
build elf 07ae2475e10f Point()
build cycles 27d193563bb3 Point()
status  path
built   build/store/27d193563bb38f467c1e/b62ca4061b84eee0e11c
summary: 2 built

$ xflow get cycles cpu=small,big sw.bench='*'
cpu    sw.bench  status  path
small  hello     fresh   build/store/27d193563bb38f467c1e/b62ca4061b84eee0e11c
small  sort      built   build/store/e0ab9e120d516aaca119/01c0ddbfff56528f2575
big    hello     built   build/store/c787eb57185b43e6497e/1187d3633ec3deea863b
big    sort      built   build/store/3cc55610e4192846dcca/3e5abb2ec28ab4fbaa15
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
cycles  cpu=big
  status  fresh -> use
  rule    simulate
  id      c787eb57185b43e6497e
  fp      1187d3633ec3deea863b
  path    build/store/c787eb57185b43e6497e/1187d3633ec3deea863b
  reads
    cpu.top     'big_core'
    cpu.icache  16384
  files  none
  fields
    cycles  191
  deps
    elf  07ae2475e10f  fresh -> use

$ echo '// tweak' >> sw/hello.c
$ xflow get cycles cpu=small,big sw.bench=hello --dry
kind    id            status          point
elf     07ae2475e10f  stale -> build  cpu=small sw.bench=hello
cycles  27d193563bb3  stale -> build  cpu=small sw.bench=hello
cycles  c787eb57185b  stale -> build  cpu=big sw.bench=hello
```

`show` shortens long values (a list of hundreds of files, say) and only counts the input files
when there are many. It says which, and how to see one in full: `--part fields.files`,
`--part reads.cpu.top`, `--part files` (each file's hash, then its name), or `-v` for all of
it. `--json` gives the same as JSON, and `--explorer` opens the artifact's store folder in your
file manager (Finder, Explorer, or the desktop's default). `xflow ls --stored` lists what the store holds, by
kind: each artifact's point, whether it is fresh or stale, and when it was built (add kinds,
or `--status stale`, to narrow it). On a terminal, output is coloured: labels bold, main
values highlighted, the rest dim. `XFLOW_HEADERS=magenta|underline|bar|caps` picks how section
headers look, `NO_COLOR=1` turns colours off, and pipes get plain text.

An artifact has two hashes:

- **id** is what it *is*: the rule, its `version`, the values it read, its glob patterns and
  the ids of its deps.
- **fp** is what it was *built from*: the id, the rule's code, the contents of its files and
  the fps of its deps.

Only what is needed gets built. If `cycles` is up to date, asking for it runs nothing, even when
the `elf` it was made from was deleted or has become stale; `--dry` then shows `elf` as
`missing -> skip`. It is built once something that has to run reads it, or when you ask for it.

When a source file or a dep changes, the id stays the same and the entry becomes **stale**.
Stale entries are rebuilt by default. For long steps, mark the rule `sticky=True`: its stale
entries are then reused with a warning until you pass `--rebuild` or `--stale=rebuild`.
`--stale=reuse` reuses every stale entry.

When only the rule's code changed (its inputs are the same), the entry is **outdated**. It is
reused with a warning, so adding a report or tidying a rule doesn't rerun a long step.
`--rebuild` renews everything outdated or stale; `--rebuild KIND,...` rebuilds those kinds
even when fresh. When a change makes old results wrong, bump the rule's `version=`: that is a
new id, so old entries don't count. Docstrings, comments and formatting are not code here.

A field added to a kind is absent from builds made before it. Old builds stay usable; a rule
that reads the missing field fails with a message naming the builds to renew:

```text
FAILED cycles(sw.bench=median): elf.size: this elf build (3f2a…, built 2026-12-14) has no field 'size'; ...
  inputs built by older code, lacking fields elf.size:
    xflow get elf sw.bench=median --rebuild elf
  or renew everything outdated:
    xflow get cycles sw.bench=median --rebuild
```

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

`get`, `sweep` and `plan` take the CLI options as keyword arguments: `stale=`, `force=` (kinds to rebuild), `renew=True` (like a bare `--rebuild`),
`jobs=`.

That's the core. The patterns below are all built from rules and points.

## Web UI (optional)

```sh
xflow web                         # http://127.0.0.1:8765/, localhost only (--host to change)
```

![The web UI on the cpu_sweep example, filtered to cpu=picorv32: browse pane, artifact graph, jobs and output](docs/webui.png)

`xflow web` serves a single page over the project, as an alternative to the terminal.

- **The graph** shows every stored artifact plus whatever you plan or build from the page.
  - Each node's edge colour gives its state: green fresh, amber stale, red failed, blue
    running; dashed means missing.
  - Hover a node (or tap it on a phone) to read its point and fields. Paths are links that open
    the file in a new tab, and the popover stays open while you move into it.
- **Browse** (left) has search, status and kind filters, your watched requests, the selected
  artifact's details (config reads, files, deps, store entry, Build/Rebuild) and the
  project's declarations.
  - **Variants and params** filters by the config artifacts depend on, through their deps and
    defaults included: `cpu=picorv32` keeps everything built for picorv32, plus what doesn't
    depend on the CPU at all (tick "also hide..." to drop those too).
  - Shift-click a chip, or a status pill in the header, to hide what it matches instead
    (right-click or long-press works too); click it again to show it.
  - The **Filter** button above the graph shows how many filters are on. On a phone it opens
    the same controls as a sheet.
- **Output** (right) lists the jobs (builds, actions and commands) with their results:
  - a row per requested point, with its status, fields and store entry;
  - hovering a row lights up its node in the graph and its values among the filters;
  - clicking a row selects the node and centers the graph on it;
  - a finished `get` brings its results into view by itself.
  The log of a running build can be followed live.
- **New request** and the **command line** under the graph take the same commands as `xflow`:
  `get ... [--dry]`, `do ...`, `show`, `ls`, `check`, `gc`, `runs`. `--workers`, `--on` and
  `--hub` work here, too; what the other machines say is shown with the job.

Panes resize and collapse. On a phone they become tabs, and light and dark mode both work.
Graphs of thousands of artifacts stay smooth: only what's on screen is drawn, and zoomed out
the nodes become coloured blocks by status.
The page is prebuilt into the package; its sources live in [webui/](webui/README.md) and
need npm only to change it. The server is `pycrossflow/web.py`, standard library only, and
lies outside the core's line budget.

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
- **Tool versions.** A params field, with a `@property` for the binary's path below the install
  root (`Vivado/2024.2/bin/vivado`). An upgrade then changes exactly the ids of the rules that
  read it. Keep the root itself in a module constant (`XILINX / c[Tools].vivado_bin`): an
  absolute path in a config value gives every machine its own ids. To follow what is
  installed, make the version a derived value that asks the tool:
  `return tool_version("vsim", "-version")` (the first line it prints, or `"missing"`).
- **Results that can move.** Another checkout or machine can use a stored result as it is,
  unless it holds absolute paths. `Path` fields are stored relative. For what a rule writes
  itself, `rel(path)` gives the path as seen from the out dir:

  ```python
  def run(out):
      (out / "files.f").write_text("\n".join(rel(p) for p in [netlist.v, *srcs]))
      sh(["verilator", "-f", "files.f", ...], cwd=out)
  ```

  Tools also get `$XFLOW_ROOT` (the project) and `$XFLOW_STORE` (the directory of the
  `<id>/<fp>/` entries), for file formats that expand variables. `xflow check` searches what is
  stored for absolute paths that are left, without building anything:

  ```
  $ xflow check
  simulator  cpu=small  build/store/14cb…/1f0c…
    field cmd         1×  /home/me/soc/build/store/14cb…/1f0c…/Vtop
    files.f (line 1)  2×  /home/me/soc/rtl/core.sv

  6 results checked: 1 with absolute paths
  ```

- **Variants from a registry.** `Sw.variant(name, dir=name, default=i == 0)` in a loop over a
  list of programs, boards or testbenches.
- **Interactive steps.** GUIs, programming a board or running software on it make no
  artifact; they are *actions*. An action plans what it needs like a rule, and its `run(work)`
  runs in the main thread once that is built:

  ```python
  @flow.action(when=Fpga)
  def program(c):
      bit = c.need(Bitstream)
      def run(work):                      # empty <store>/work/program/, terminal attached
          sh(["openFPGALoader", bit.bit])
      return run
  ```

  `xflow do program` builds the bitstream if needed, then programs the board;
  `xflow do program --dry` shows what it would build.
- **Sharing a machine.** `resources` are counted per process. When several `xflow` commands
  (checkouts, projects) run at once, give `Flow(resources=..., hold=fn)`. `fn(demand, label)`
  is a context manager around each build and each action that declares `resources`. It can
  wait for and hold slots in a machine-wide pool:

  ```python
  flow = Flow(resources={"cpu": 16, "vivado": 1, "board": 1}, hold=slots.hold)

  @flow.action(resources={"board": 1})    # actions declare resources for the hold only
  def program(c): ...
  ```

  pycrossflow ships no pool. `flock`ed slot files in a shared directory are one way to
  build it (spec §7).
- **Several machines.** Tag the rules whose results take long, and name the machines on the
  command line; the project itself knows nothing about them:

  ```python
  @flow.rule(Bitstream, heavy=True, resources={"cpu": 8, "vivado": 1})
  ```

  ```
  $ xflow get bitstream --workers lab1,lab2     # fetch it if one of them has it, else build it here
  $ xflow get bitstream --on lab1               # build what is missing on lab1, and fetch it
  $ xflow get bitstream --on lab1,lab2,lab3     # on the first of them that is free
  $ xflow runs lab1,lab2,lab3                   # what they are building, for whom; --stop RUN, --log RUN
  ```

  This needs SSH access with a key, and on every machine the same sources in a checkout with
  pycrossflow (say, in a venv in the project). `lab1` means the same place below the home
  directory as here; otherwise write `lab1:/work/soc`.
  - pycrossflow compares hashes: a result is fetched only if it was made from exactly the sources
    here, and `--on` refuses to build if lab1's differ, naming the file, parameter or rule.
  - Heavy inputs that are here are sent to lab1. Small things are built where they are needed.
  - The run on lab1 survives a broken connection; the same command joins it again. `--detach`
    doesn't wait at all. Ctrl+C stops it. `--on .` does the same on this machine.
  - Runs on one machine share its `cpu`s, its `ram` (in GB) and whatever else the flow counts, in
    the order they came. So let heavy rules say what they need: `resources={"cpu": 8, "ram": 64}`.
  - How the checkouts are kept the same is up to you: git, or a copy of this one, uncommitted
    changes included: `rsync -a --delete --exclude={.git,build,.venv} ./ lab1:work/soc/` (this
    deletes what lab1 has and you don't).
  - `--dry` shows what would come from where.
  - If the tools come from a Nix flake, tell where it is:
    `export XFLOW_SHELL="nix develop ~/eda-flake --command"`.
  - Results have to work anywhere, so see "Results that can move" above.

- **Several people.** Those who work on the same project share a folder, the hub, on any machine
  that all of them reach with SSH:

  ```
  $ ssh srv 'mkdir /srv/soc-hub && chgrp asic /srv/soc-hub && chmod 2775 /srv/soc-hub'    # once
  $ xflow get bitstream --hub srv:/srv/soc-hub                    # fetch it, or build it here
  $ xflow get bitstream --hub srv:/srv/soc-hub --on lab1,lab2     # or build it on lab1 or lab2
  bitstream 3908a3c22d33: being built by ann@desk7 on lab1; waiting for it (--rebuild bitstream doesn't)
  $ xflow gc --hub srv:/srv/soc-hub --days 60                     # now and then
  ```

  - The heavy results that a command used are on the hub afterwards, whoever built them and
    wherever. To share what you have already, give the same command with `--hub`.
  - What somebody else is building is waited for. If they give up, you build it.
  - Copies between lab1 and the hub pass through your machine, unless both are on the same one. So a
    hub on the biggest worker, or in a folder that is mounted here, saves the most time.
  - Whoever can write to the hub can give you a result; share it with people you trust.
  - Nobody wants to type this: `alias xget='xflow get --hub srv:/srv/soc-hub --on lab1,lab2'`.

- **Tools that start themselves.** For launchers that don't use `sh()`, such as notcl's
  `TclTool.cmdline()`, wrap the command line with `logged(cmd)`: inside a job the tool's output
  goes to the job's `crossflow.log`. What Python code prints in a job goes there too, so
  tool wrappers can just `print()`. List helpers and tool wrappers a rule calls in
  `uses=[...]`, so editing them makes the rule's builds outdated.
- **Several modules.** A project can be a package: `crossflow/__init__.py` declares the
  parameter space and kinds, and modules beside it hold the rules and actions by area. They
  are imported automatically. Rules are named after their function, so moving one between
  modules keeps its artifacts.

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
xflow get KIND [ASSIGN ...] [--dry] [--stale auto|reuse|rebuild] [--rebuild [K1,K2]] [-j N] [--link DIR] [--json]
          [--workers M1,M2] [--on M1,M2 [--detach]]   # results from other machines, and builds there
          [--hub HOST:PATH]        # heavy results shared with other people
xflow show KIND [ASSIGN ...] [-v] [--part PART ...] [--json] [--explorer]
                                 # id, fp, status, reads, input files, fields, dep tree;
                                 # PART: reads, files, fields, deps, ..., reads.KEY, fields.NAME
xflow do ACTION [ASSIGN ...] [--dry] [--stale ...] [--rebuild ...] [-j N] [--workers ...] [--on ...]   # one point
xflow ls [-v] [--json]           # groups, params, kinds, rules and actions by module, resources
xflow ls --stored [KIND ...] [--status S1,S2] [--json]   # stored artifacts by kind: point, fresh/outdated/stale
xflow check [KIND ...] [--json]  # absolute paths left in stored results, which tie them to this machine
xflow gc --hub HOST:PATH --days N   # what nobody has used for N days
xflow gc [--on M1,M2]            # keep what `latest` entries reach; delete the rest, failed/, work/ and runs/; not while something builds
xflow runs [M1,M2] [--stop RUN | --log RUN] [--json]   # what was started with --on, and what is in use there
xflow web [--host H] [--port P] [--open]   # the optional web UI
```

Global option: `-f PATH` selects the project file. By default, `crossflow.py` is found by
walking up from the current directory.

Exit codes:

- 0: success, including results that are n/a or infeasible
- 1: a build failed or was blocked, an action didn't run or raised, or `xflow check` found something
- 2: a usage, configuration or project error (nothing was built), or `xflow gc` while the store is in use
- 130: interrupted (Ctrl+C); unfinished builds are discarded on the next run

Plan context `c`:

| call | effect |
|---|---|
| `c[Cls]`, `c["key"]` | tracked reads |
| `c.peek(key)` | untracked read, for execution hints only |
| `c.values(key)` | the domain of a key |
| `c.need(Kind, overrides, optional=, **groups)` | declare a dep |
| `c.value(...)` | declare a dep and block until it is built (dynamic dep) |
| `c.files(*globs, optional=False)` | declare source files |
| `c.file(path)` | declare one source file; an error unless exactly one matches |
| `c.skip(reason)` | mark the request n/a |

Store layout. The default location is `build/` in the project; set `$CROSSFLOW_STORE` to
put it elsewhere, for instance to share one between checkouts.

```
store/<id>/<fp>/    out dir: outputs, result.json (written last: completion marker), meta.json, crossflow.log
store/<id>/latest   fp of the build last built or used
store/<id>/.lock    flock; builds of one id are serialized across processes
failed/<kind>-<id>-<ts>/
```

Builds happen in place, because EDA tools embed absolute paths in their outputs. A build
whose inputs changed while it ran (its files, or a dep's, edited meanwhile) is kept with a
`inputs-changed` marker and a warning: it may be of either version, so it is never fresh. A
sticky rule reuses it as stale; otherwise the next run rebuilds it.

## Upgrading from 1.4

2.0 lets several people share heavy results and builds, with `--hub`. It is a beta: tell what is
missing. Nothing needs doing, and results built with 1.\* stay fresh. All machines need the same
version.

- `Engine(source=)`, if you wrote such an object yourself: it needs a `finish()`.

## Upgrading from 1.3

1.4 lets many runs share many machines: `--on` with several names, a queue on each machine, `xflow
runs`, and `xflow gc --on`. Nothing needs doing. Every machine has to get the new version.

- **`ram` is a resource without being declared,** in GB, by default all the machine has. A project
  that counts `ram` itself, in its own unit, keeps its own number.

## Upgrading from 1.2

1.3 shares heavy results between machines (`heavy=True`, `--workers`, `--on`; see "Several
machines" above). Nothing needs doing, and existing builds stay fresh; adding `heavy=True` to a
rule changes no hash.

- **`xflow gc` keeps what the sources make now.** After you undid a change, the result for the
  current sources was there and used, but `gc` deleted it in favour of the one built last.
  Now a result counts as the latest when it is used, too.

## Upgrading from 1.2.0

1.2.1 fixes two bugs and removes leftovers from before 1.0.

- **`xflow gc` could delete what a running build or action was using,** and the result it had
  just finished. It now refuses until nothing uses the store. Let builds that 1.2.0 or older
  started finish before you run it.
- **Files outside the project, named by an absolute path,** such as `c.files("/opt/pdk/*.lib")`,
  now count under that path, not under the way there from the project. Moving the project
  no longer makes builds that use them stale. **They, and what is made from them, become stale
  once with this version.** `xflow get ... --dry` shows what would be rebuilt; sticky rules
  reuse their builds, and `--stale reuse` does so for all.
- **`--force KIND` is gone.** It has been a hidden name for `--rebuild KIND` since 0.5.
- **A `.crossflow/` folder from before 0.4** is no longer pointed out; see below for how to move it.

## Upgrading from 1.1

1.2 helps to keep absolute paths out of results: `rel()`, `$XFLOW_ROOT` and `$XFLOW_STORE` for
tools, and `xflow check`. Nothing needs doing, and existing builds stay fresh.

- **A `Path` field into another artifact's entry** is stored in a new form, so that it holds
  wherever the store is. pycrossflow 1.1 and older read such a field as absent: don't use one
  store with both.

## Upgrading from 1.0

1.1 builds less, and gives the same hashes on every Python version. Nothing needs doing, but
expect:

- **Deps nothing needs are skipped.** Before, a missing or stale dep was built even when
  everything made from it was up to date. The summary counts them (`1 skipped`). To build one
  anyway, ask for it (`xflow get elf ...`) or name it: `--rebuild elf`.
- **On Python 3.11 and 3.12, existing builds show as outdated,** because the hash of a rule's
  code now equals the one Python 3.13 gave. They are reused with a warning until you renew
  them with `--rebuild`. On 3.13, nothing changes.

## Upgrading from 0.7

1.0 changes nothing in the API or the store: a 0.7 project and its builds carry over as they
are. From 1.0 on, versions follow semantic versioning: a change that needs you to act bumps
the major version.

## Upgrading from 0.6

0.7 lets processes share resources. Nothing needs doing; if you use it, expect:

- **`Flow(hold=fn)` wraps each build and action.** `fn(demand, label)` is a context
  manager, entered with the declared `resources` whenever they aren't empty (spec §7). A
  project that wrapped rule plans itself to hold slots (by replacing `flow.rule`, or
  swapping `rule.fn`) can pass its pool's `hold` instead. Builds then enter it before their
  out dir and `build` line, so the time waiting for a slot isn't counted as build time.
- **Actions take `resources=`.** They reach only the hook and `xflow ls` (a new column).
  The executor still runs actions in the calling thread, after their deps.
- **`describe()` gives every action a `resources` entry** (`{}` when none are declared).

## Upgrading from 0.5

0.6 adds helpers projects used to write themselves (`Group.variant(..., default=True)`,
`c.file()`, `tool_version()`). Nothing needs doing, but expect:

- **Python output in a job goes to its log.** `print()` and `sys.stderr` inside a run now
  land in the job's `crossflow.log`, like `sh()` output, instead of on the terminal. A
  `note()`-style helper that wrote to `job_log()` can become a plain `print()`.
- **Builds whose inputs changed while they ran are kept as stale.** They get an
  `inputs-changed` marker and a warning, and are rebuilt next time (sticky rules reuse
  them with a warning). This covers the files of their deps too.
- **`flow.root` is right while the project imports.** In a `crossflow/` package it used to
  be `crossflow/` itself until `load()` finished; a hand-computed project root can go.

## Upgrading from 0.4

0.5 tells code changes apart from input changes. Nothing needs doing, but expect:

- **Outdated, not stale.** An entry whose rule code changed but whose inputs didn't is now
  *outdated* and reused, with one warning per command. Before, it was rebuilt. `--rebuild`
  renews such entries; bump `version=` on a rule whose old results are wrong.
- **Docstrings no longer count as code.** Rules with docstrings show as outdated once after
  upgrading. They are reused, so nothing reruns.
- **`--force KIND` is now `--rebuild KIND`.** A bare `--rebuild`
  renews everything that isn't fresh, sticky rules included. Put it after the kind and
  assignments, or write `--rebuild=KIND`, so it doesn't swallow the kind.
- **New fields are absent from old builds.** No default is needed; a rule that reads one
  fails and says what to rebuild. `getattr(a, "f", None)` works for optional reads.
  `MissingField` is a `FlowError` and an `AttributeError`.

## Upgrading from 0.3

The store moved from `.crossflow/` to `build/` in 0.4. Projects and fingerprints are unchanged,
so a moved store stays fresh and nothing is rebuilt:

```sh
mv .crossflow build                  # in each project (and add build/ to .gitignore)
```

- **To keep the old folder** instead: `export CROSSFLOW_STORE=.crossflow`.
- **If your project already uses `build/`** for something else (a CMake tree, say), point
  `CROSSFLOW_STORE` elsewhere. pycrossflow only writes `build/store/`, `build/failed/`,
  `build/work/` and `build/web.json`, but `xflow gc` empties `failed/` and `work/`.
- **Globs:** files in the store never match `c.files()`. `build/` isn't hidden as
  `.crossflow/` was, and a `**` glob from the project root would otherwise take a rule's
  outputs for its inputs. It still walks the folder, so for a big store, glob from the source
  folders instead.

## Upgrading from 0.2

Rules are now named after their function rather than `module.function`
(`crossflow.syn` → `syn`), so each rule without an explicit `name=` gets a new id once.
Existing store entries then show as missing, sticky ones included. To keep a rule's entries,
give it `name="crossflow.<function>"`. Nothing else breaks: `flow.plan()` still returns a
list of nodes, now with `.rows`.

## License

pycrossflow is released under the [MIT License](LICENSE). The web UI's built page bundles
Preact and dagre (which includes graphlib), both MIT; their notices ship next to it, in
`pycrossflow/webui/THIRD_PARTY_LICENSES.md` (`npm run build` writes it).
