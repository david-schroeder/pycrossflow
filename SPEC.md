# pycrossflow — parameter-space design flows (spec v0.3)

*A minimal Python flow framework for hardware projects whose structure is a sparse product of actors × configurations × contexts × variants. A more flexible successor to pydesignflow.*

## 0. Why

pydesignflow models a project as hand-named Block instances with tasks. Variation means instantiating a Block once per configuration under a new name. So every combination of actor, configuration, context and variant has to be listed and named by hand. Sharing between combinations (one compiled benchmark used by every cache configuration) also has to be wired by hand.

pycrossflow makes the **parameter space** the main structure. Steps are generic rules. A request names an artifact kind and a point, or a sweep of points. The build graph, and all sharing between points, follow automatically from which parameters each rule actually reads.

## 1. Principles

1. **Two concepts.** *Rules* say how to make a kind of artifact, or, as *actions*, how to do something that makes no artifact (§4.8). *Points* say where in the parameter space. Actors, contexts, variants, capabilities, sweeps, aggregation and glue are usage patterns (§9), not framework features.
2. **Identity follows reads.** An artifact's identity depends only on the parameters its rule read and on the identities of its inputs. Sharing across points is automatic and exact.
3. **Everything is declared.** Every config key and every artifact field is declared, with a type, in a Python class. Typos and missing values fail when the project loads or when a point is built, before anything runs.
4. **Plain Python, structured where it helps.** Config namespaces, artifact kinds and the project are classes; rules are functions. No DSL, no required YAML, stdlib only.
5. **The user controls expensive work.** Staleness is always detected. Rerunning long steps is a policy choice (§5.3).
6. **Inapplicability and infeasibility are data**, not crashes, so a sweep over a sparse space works as is.
7. **Small.** Every feature has to justify itself against principle 1. At most 2300 lines for the core (§13).

## 2. Glossary

| Term | Meaning |
|---|---|
| flow | the project object (`Flow`) that config classes and rules register with |
| key | dotted string naming one config field, e.g. `cpu.icache` |
| group | a `Group` subclass declaring the fields of one selectable dimension, e.g. `Target`. Its key (`target`) holds the selected variant's name |
| variant | a concrete subclass of a group that supplies values for its fields, e.g. `NexysVideo` (`target=nexys_video`) |
| params | a `Params` subclass: a namespace of fields with defaults and no variants, e.g. `Sw` (`sw.bench`, `sw.flags`) |
| axis | a key with a known domain: every group key, and params fields declared with `Axis` |
| point | immutable recipe: explicit variant selections + explicit field values; flattens to a config |
| artifact kind | an `Artifact` subclass declaring the fields of a result, e.g. `Bitstream` (CLI name `bitstream`) |
| rule | function that plans how to produce one kind; may have an applicability condition |
| action | rule without an artifact: plans what it needs, then does something (a GUI, programming a board); never stored |
| plan | cheap phase of a rule: reads config, declares inputs, returns a run function |
| run | expensive phase: writes files into an output dir, returns the artifact |
| dep | handle to another artifact requested during plan |
| heavy | said of a rule whose results are worth fetching from another machine (§8.5) |
| id | hash of what an artifact *is*: rule, version, values read, glob patterns, dep ids |
| fp | fingerprint of what it was *built from*: id, rule code, file contents, dep fps |
| store | directory of built artifacts indexed by id and fp |

## 3. Configuration

### 3.1 Groups and variants
```python
from pycrossflow import Flow, Group

flow = Flow(resources={"cpu": 16, "vivado": 2})

@flow.config
class Target(Group):                     # key "target"; fields "target.kind", ...
    kind: str

class Fpga(Target, abstract=True):       # shared structure, not selectable
    kind = "fpga"
    part: str

class NexysVideo(Fpga, default=True):    # variant "nexys_video"
    part = "xc7a200tsbg484-1"

class ArtyA7(Fpga):                      # variant "arty_a7"
    part = "xc7a100tcsg324-1"

class Sky130(Target):                    # variant "sky130", adds its own field
    kind = "asic"
    pdk: str = "sky130A"
```
- A direct subclass of `Group` is a group root. Register it with `@flow.config`; its subclasses are collected when the project finishes loading. The group key is the root's class name in snake_case, or the `name=` class keyword.
- Fields are class annotations and are inherited. Values are class attributes, also inherited and overridable.
- Every subclass is a variant unless it is declared with `abstract=True`. That keyword is not inherited. A variant must have a value for every field it has; otherwise loading fails with an error naming the class and the missing fields.
- Variant names are snake_case class names (`NexysVideo` → `nexys_video`: insert `_` before an uppercase letter that follows a lowercase letter or digit, then lowercase), or the `name=` keyword, e.g. `class PicoRV32(Cpu, name="picorv32")`. Duplicate names in a group are an error.
- At most one variant per group has `default=True`. If a group has no default and no selection, reading any of its fields, or using one of its classes in `when`, is an error ("no variant of `cpu` selected").
- Variants can subclass variants (`class NexysVideoSlow(NexysVideo)`) to make variants of variants.
- `Target.variant(name, base=None, *, default=False, **values)` creates a variant programmatically, e.g. from a board list kept in a TOML file or a project's registry of programs; `default=True` makes it the group's default. Its class name is the variant name in CamelCase (`rv32ui-add` → `Rv32uiAdd`). Fields called `name`, `base` or `default` can't be given this way.
- Reserved: the class attribute `implies` (§3.4) and the class keywords `name`, `default`, `abstract`. Field names must not start with `_`.

### 3.2 Params
```python
from pycrossflow import Params, Axis

@flow.config
class Sw(Params):                        # keys "sw.isa", "sw.flags", "sw.bench"
    isa: str = Axis("rv32imc", ["rv32i", "rv32imc"])
    flags: str = "-O2"
    bench: str = Axis("coremark", lambda: sorted(p.stem for p in Path("sw/bench").glob("*.c")))
```
- Every params field needs a default. The namespace is the snake_case class name or `name=`.
- `Axis(default, values)` adds a domain (type checkers see it as its default's type, so `isa: str = Axis(...)` checks): a list, or a zero-argument callable evaluated at most once per invocation. Domains are used for `*` expansion and `c.values()`.
- Params have no variants. Use a group when you need variants.

### 3.3 Types and validation
Allowed config field types are `str`, `int`, `float`, `bool`, `list[...]`, `dict[str, ...]` and `X | None`. Values are checked shallowly against the annotation; container element types aren't checked. Mutable defaults are copied, never shared.

Validation happens at two points:
- **When the project loads:** variants are complete, class values have the right types, names are unique, reserved words aren't used, and every key in an `implies` exists.
- **When a point is built** (CLI, API, overrides, presets):
  - an unknown key is an error that lists the closest matches (`cpu.icahce` → did you mean `cpu.icache`?);
  - a key that isn't a field of the selected variant is an error (`target.part` with `target=sky130`);
  - a type mismatch is an error;
  - an unknown variant name is an error.

Reading an undeclared key anywhere, including in `when`, is an error. Declared keys always have a value, so a key can't be missing at run time.

### 3.4 Points, flattening, presets
A point is `(selections, sets)`: explicit variant selections plus explicit field values. A variant can act as a preset by implying selections or values in other groups through a class attribute, e.g. `implies = {"cpu": "turvo32", "cpu.icache": 8192}`.

Flattening turns a point into a config:
1. **Resolve selections.** Precedence is explicit > implied by a selected variant > `default=True`. Iterate to a fixpoint, since implied selections can imply further ones. A cycle or non-convergence is an error.
2. **Apply values.** Start from params defaults. Then apply each selected variant's field values, then `implies` values. A variant's `implies` values come after the variants it implies, so the more specific preset wins. If two `implies` not ordered by implication set the same key to different values, raise an error naming both.
3. **Apply explicit sets** last. They always win and survive changes of selection, as long as the key is still valid.
4. **Validate** (§3.3).

Points are hashable and cheap, and flattening is memoized.

### 3.5 Derived values
A `@property` on a group or params class is a derived value, read like a field: `c[Tools].vivado_bin`, or the key `tools.vivado_bin`. It is evaluated on an instance of the selected variant populated with the flattened values. Reads inside it aren't tracked; its resolved value is recorded instead (§5.1). So changing a property's code changes the ids of exactly the rules that read it. Properties can't be set from the CLI.

### 3.6 Overrides
`c.need(Kind, {...})` and the Python API take override dicts. A group key selects a variant (by name or by class: `{"cpu": PicoRV32}`); a dotted key becomes an explicit set. The point is then re-flattened and re-validated, so fields of a replaced variant disappear.

## 4. Rules

### 4.1 Artifact kinds
```python
from pycrossflow import Artifact

class Filelist(Artifact):                # CLI name "filelist"
    top: str
    files: list[Path]
    defines: dict[str, int]

class Simulator(Artifact):
    cmd: list[str]
    def command(self, elf: Path) -> list[str]:
        return [a.replace("{elf}", str(elf)) for a in self.cmd]
```
- Fields are annotations. Besides the config types, `Path`, `list[Path]` and `dict[str, Path]` are allowed, and defaults are allowed. Methods are allowed; they are code and aren't stored.
- Artifacts are constructed with keyword arguments. Missing or unknown fields and shallow type mismatches raise.
- The kind name is the snake_case class name, or the `name=` class keyword. Kinds are registered by the rules that produce them; two different classes with the same kind name are an error.
- Reserved attribute names: `out` (the artifact's directory) and `meta` (its `meta.json` as a dict).

### 4.2 Declaration
```python
@flow.rule(Bitstream, when=Fpga, sticky=True, heavy=True, resources={"cpu": 8, "vivado": 1})
def implement(c):
    fl = c.need(Filelist)
    part, seed = c[Fpga].part, c[Impl].seed
    def run(out):
        sh(["vivado", "-mode", "batch", ...], cwd=out)
        return Bitstream(bit=out / "top.bit", wns=parse_wns(out / "timing.rpt"))
    return run
```
| param | meaning |
|---|---|
| kind | the `Artifact` subclass produced (positional) |
| when | applicability: a variant class (the rule applies when the selected variant of that class's group is that class or a subclass of it), a callable on an untracked config view, or a list of these that must all hold. Exceptions propagate |
| version | bump to force a new identity, e.g. after changing a helper function |
| sticky | stale entries are reused with a warning unless a rebuild is asked for (§5.3) |
| heavy | the results take long to build, so commands that name other machines look for them there first (§8.5); no effect otherwise |
| resources | demands for the scheduler, and for the flow's `hold` (§7); default `{"cpu": 1}` |
| name | stable rule name; default: the function's `__qualname__` (not its module, so moving a rule between modules keeps its id) |
| uses | functions, classes or modules the rule's run calls; their source joins the rule's code hash (§5.2) |

### 4.3 Plan context `c`
| call | effect |
|---|---|
| `c[Cls]` | view of a group's selected variant or of a params namespace; typed as `Cls` for IDEs. Each field or property read is tracked separately. `Cls` may be a subclass such as `Fpga`; if the selected variant isn't one, that's an error (use `when=Fpga`) |
| `c["dotted.key"]` | tracked read of one field by key |
| `c.peek(key)` | untracked read, only for execution hints (threads, verbosity) |
| `c.values(key)` | domain of a group key or an `Axis` field (untracked; changes show up through dep ids) |
| `c.need(Kind, overrides=None, /, *, optional=False, **groups)` | declare a dep at the current point + overrides; returns a `Dep` typed as `Kind`. `**groups` is sugar for selecting variants (`cpu="picorv32"`). With `optional=True`, returns `None` instead of propagating `NotApplicable` |
| `c.value(Kind, overrides=None, /, **groups)` | like `need`, but blocks until the artifact is built and returns it (dynamic dependency, §4.7) |
| `c.files(*globs, optional=False)` | declare source files (globs relative to the project root); returns a sorted `list[Path]` of normalized absolute paths. Patterns go into the id, contents into the fp. An absolute pattern is for files outside the project that have the same path everywhere (`/nix/store/...`); they are hashed under that path. Warns if a pattern matches nothing, unless `optional=True` |
| `c.file(path)` | declare one source file (a path or glob relative to the project root) and return its absolute `Path`; a `FlowError` during plan unless it matches exactly one file. For constraint files, pinouts and other single files named by config |
| `c.skip(reason)` | raise `NotApplicable` |

Plan must be a deterministic function of its tracked reads, its declared files and the values returned by `c.value`. It returns the run callable.

**Sealing.** After plan returns, `c` and every view obtained from it are sealed: any further use raises, with a message saying which value to read during plan. Only `Dep` handles carry into run. So plan reads the values run needs into local variables. This guarantees the id can't miss a value that run uses.

### 4.4 Run
`run(out: Path) -> Kind`. `out` is the artifact's final directory, initially empty, and run may write anything under it. Run must return an instance of the rule's kind; anything else is an error. `Dep` handles are resolved by then:
- `fl.files` reads a field of the dep's artifact;
- `sim.command(...)` calls one of its methods;
- `fl.out` is its output directory.

Helpers:
- `sh(cmd, *, cwd=None, env=None, capture=False)` runs a subprocess. `cmd` items may be `str` or `Path`. It tees the command and its output into the current job's `out/crossflow.log` (found via a contextvar), sets `XFLOW_ROOT` and `XFLOW_STORE` (below), raises `CommandFailed` on a nonzero exit, and returns stdout when `capture=True`. `CommandFailed` carries `.returncode` and `.output` (the captured stdout, or None), so a nonzero exit can be data: `try: sh(...) except CommandFailed as e: rc = e.returncode`.
- `rel(path, start=None) -> str` is `path` relative to the job's out dir, or to `start`, for what run writes: file lists, scripts, links. Paths into the project or the store become relative; others (`/opt/...`, `/nix/store/...`) are returned as they are, so a mixed list can go through it. It takes absolute paths and works in builds and actions only.
- In a build or action, tools started with `sh()` or `logged()` get `XFLOW_ROOT` (the project) and `XFLOW_STORE` (the directory holding `<id>/<fp>/`, i.e. `$CROSSFLOW_STORE/store`), for formats that expand variables. `env=` overrides them.
- `logged(cmd) -> list[str]` wraps a command line so that, inside a job, the process's stdout and stderr are appended to the job's `crossflow.log`. It is for launchers that don't use `sh()`, such as notcl's `TclTool.cmdline()`. Outside a job it returns the command unchanged (in an action, with the two variables set).
- `job_log() -> Path | None` is the current job's log, for Python code that writes to it.
- What Python code in run prints (`print()`, `sys.stdout`, `sys.stderr`) goes to the job's `crossflow.log` as well: once a job has run, `sys.stdout` and `sys.stderr` are wrappers that write to the current job's log inside a job and pass through elsewhere. So tool wrappers can just `print()` and stay usable without pycrossflow. Threads that run starts itself don't inherit the job (a `contextvars` value), and neither do `logging` handlers created with a reference to the old stream.
- `tool_version(*cmd) -> str` (in `helpers.py`, outside the core) is the first non-empty line `cmd` prints, or `"missing"` if it can't run or prints nothing: for the derived values of a tools params class (§9.6). Cached per process; `load()` clears the cache.

### 4.5 Rule selection
To produce a kind at a point, evaluate `when` for every rule producing that kind:
- exactly one applies → use it;
- none applies → `NotApplicable`, with a reason listing the candidates;
- more than one applies → error (make the conditions disjoint).

An unknown kind name on the CLI is an error.

Several rules per kind is how *capabilities* work (§9.2).

### 4.6 Outcomes
| outcome | raised by | cached | effect on dependents |
|---|---|---|---|
| `NotApplicable` | `when`, `c.skip`, no applicable provider | no (cheap) | propagates, unless the dep was requested with `optional=True` |
| `Infeasible(reason)` | run | yes: `result.json` = `{"__infeasible__": reason}` | dependents become infeasible, with the cause chain |
| any other exception | plan or run | no | dependents are blocked; other work continues; nonzero exit |

### 4.7 Dynamic dependencies
`c.value()` makes a dependency dynamic: plan blocks until that artifact exists and can branch on its fields. This covers timing-closure loops, BMC depth escalation and design-space exploration drivers (§9.5). All deps, from both `need` and `value`, contribute their ids to the dependent's id.

### 4.8 Actions
An action is a rule without an artifact, for steps whose result is a side effect: a GUI session, programming a board, running software on hardware.
```python
@flow.action(when=Fpga)                  # name: the function name, or name=
def program(c):
    bit = c.need(Bitstream)              # same plan context as a rule
    def run(work):                       # work: <store base>/work/<name>/, emptied first
        with Vivado(cwd=work) as t:
            ...
    return run
```
- Planning works exactly as for rules, including `when`, n/a reasons, sealing and `c.value()`.
- `xflow do NAME [ASSIGN ...]` and `flow.do(name, overrides)` take exactly one point. They build the deps with the normal engine and policy, then call `run(work)` in the calling (main) thread, with the terminal: interactive tools work. The executor doesn't schedule `run`.
- `@flow.action(resources={"board": 1})` declares what `run` needs (default: nothing). The names must be declared in `Flow(resources=...)`, as for rules. The demand goes only to the flow's `hold` (§7), which is entered around `run`, so an action can wait for a board that other processes share.
- Nothing is stored or hashed. `flow.do` returns what `run` returns. An n/a, infeasible or blocked action doesn't run.
- Actions can't be dependencies: `c.need()` of an action name is an error.

## 5. Identity, fingerprint, freshness

### 5.1 id (what it is)
`id = H(rule.name, kind, version, reads, globs, sorted dep ids)`, where `reads` is `{key: resolved value}` for every tracked field or property read. Two points that agree on everything a rule cares about, directly or through its deps, get the same id and are built once.

### 5.2 fp (what it was built from)
`fp = H(id, rule code hash, {file: content hash}, {dep id: fp of the dep entry actually used})`. It can be computed before building (input-addressed). The code hash covers the rule function's source, including a nested run, and the source of everything listed in `uses=` (functions, classes, whole modules). Comments, formatting, docstrings and decorators don't count, and the hash is the same on every Python version. Other helpers aren't covered; list them in `uses=`, or bump `version`. File hashes may be cached per invocation, or across invocations keyed by `(path, size, mtime_ns)`. Likewise an invocation reads each glob of `c.files()` once: the rules of a sweep share their source trees.

### 5.3 Status and policy
| status | condition |
|---|---|
| fresh | an entry with exactly this (id, fp) exists, and its inputs didn't change while it was built (§5.5) |
| outdated | the latest entry for this id has the same files and dep fps, and only the rule code hash differs |
| stale | entries for this id exist, but none with this fp, and it isn't outdated |
| missing | no entry for this id, or the stored result no longer matches its kind's fields |
| n/a, infeasible, failed | per §4.6 |

Policy is set with `--stale=auto|reuse|rebuild`, default `auto`:
- `auto`: rebuild stale non-sticky entries; reuse the latest entry of a stale sticky rule, with a warning.
- `reuse`: reuse the latest entry of every stale rule, with a warning.
- `rebuild`: rebuild every stale entry, sticky or not.

Outdated entries are reused, whatever the stale policy; one warning per invocation lists them. Reusing one keeps its fp, so dependents stay fresh.

`--rebuild` (no value) rebuilds everything that isn't fresh: outdated, and stale ones, sticky included. `--rebuild KIND,...` rebuilds those kinds even when fresh. Decisions are made bottom-up: a dependent's fp uses the fp of the dep entry actually chosen. So reusing a stale netlist gives a consistent downstream fp.

**Only what is needed is built.** Everything is decided before anything is built; a dep that isn't up to date counts as built from what is there now, so its fp is known. Building then goes top-down. Needed are:
- the requested artifacts, an action's deps, and the deps of `c.value()`;
- all direct deps of what is built;
- the deps whose missing entries a needed artifact points into, through a `Path` field or a path within a string (a dep's file passed on). Paths written inside files aren't seen;
- what `--rebuild` asks for: the named kinds, or whatever is outdated or stale, anywhere below a request.

A dep that isn't up to date but isn't needed is *skipped*: `--dry` shows `missing -> skip`, the summary counts it. So a fresh or reused artifact runs nothing, even where its inputs are gone or can't be built. Once the deps a node waited for are built, it is decided again: they may have turned out infeasible, or their inputs may have changed meanwhile (§5.5).

Changing a kind's fields doesn't change ids. A stored result is loaded with the fields it has, if their types still match; other fields take the class default if there is one and are *absent* otherwise. Fields the class no longer declares are ignored. Reading an absent field raises `MissingField` (a `FlowError` and an `AttributeError`). When it fails a build, the message lists the outdated deps lacking fields and the commands to rebuild them.

### 5.4 Hashing
Canonical JSON (sorted keys, compact separators, tuples as lists), hashed with SHA-256, hex truncated to 20 characters.

### 5.5 Inputs edited during a build
An fp is computed from the files' contents before the build, but the tool reads them while it runs, and a dep's artifact can point at sources (a file list) that a long build reads minutes later. So after run returns, the files of the node's fp are hashed again: its declared files and those of all its deps, transitively. Unchanged files cost a `stat` (hashes are cached by `(path, size, mtime_ns)`). If any changed, the build may be of either version:
- It is committed in place as usual, with the marker file `inputs-changed` (written before `result.json`) and `inputs_changed` (the files) and `changed_key` in `meta.json`. A warning names the files.
- It is never fresh, and never outdated: it counts as stale. A sticky rule (or `--stale=reuse`) reuses it with a warning; otherwise the next run rebuilds it, in place if the files are back to what its fp says.
- Dependents' fps use its `changed_key`, unique to that build, instead of its fp (meta deps record it as `key`). So what was built on it stays fresh while it is reused, and becomes stale once it is rebuilt at the same fp.

Files added during a build that match a glob, and files a tool reads that no rule declares, aren't covered.

## 6. Store
```
build/                       # or $CROSSFLOW_STORE (shareable between checkouts/users)
  store/<id>/<fp>/           # out dir: rule outputs + result.json + meta.json + crossflow.log
                             #   (+ inputs-changed: built while its inputs changed, §5.5)
  store/<id>/latest          # fp of the completed build last built or used (written atomically)
  store/<id>/.lock
  failed/<kind>-<id>-<ts>/   # failed builds are moved here for debugging
  work/<action>/             # working directory of an action (§4.8), emptied before each run
  runs/<run>/                # a run started by another machine (§8.5): its request, log and result
```
- Files in the store never match `c.files()` globs: outputs are never sources.
- Builds happen **in place** at `store/<id>/<fp>/`, because EDA tools embed absolute paths in their outputs, so the directory can't be renamed afterwards. `result.json` is written last and marks completion. A directory without it is debris; it is removed (under the lock) before rebuilding.
- Each id has an `flock`. After acquiring it, re-check freshness, since another process may have built the artifact meanwhile.
- `result.json` holds the kind name and the artifact's fields. Paths are serialized relative to `out` (`out:`), to `store/` for those into another entry (`store:`), to the project root (`root:`), or else as absolute paths (`abs:`).
- **Results don't depend on where they are.** An id and an fp are the same on every machine, unless a rule reads this machine's paths into them (a tool's path, §9.6, or a glob naming the project by its absolute path), so an entry is at the same place within every store, and `../../<id>/<fp>/x` is valid in all of them. `Path` fields are stored that way. The rest is up to the rules: `rel()` for paths written to files, no absolute paths in `str` fields (`Path` fields, or a placeholder filled in when used, as `Simulator.cmd` in §10), and tool options that keep them out of outputs. `xflow check` (§8.2) finds what is left. Paths from an entry to project sources also need the store at the same place relative to the project, which the default is; with `CROSSFLOW_STORE`, use `$XFLOW_ROOT`.
- `meta.json` records: rule, kind, version, code hash, reads, globs + file hashes, deps (kind, id, fp, and `key` for a dep built while its inputs changed), the point recipe that first produced the artifact, timing, host, pycrossflow version, and `place` (the project, store and home directories it was built in); for a build whose inputs changed while it ran, also `inputs_changed` and `changed_key` (§5.5).
- `xflow gc` does mark-and-sweep. Roots are all `latest` entries; it keeps everything reachable from them through `meta.json` deps, deletes the rest, and clears `failed/`, `work/` and `runs/`. A result that is fresh becomes the `latest` when it is used, so after a change was undone, gc keeps what the sources make now. It is refused while a build or an action uses the store: those hold a shared `flock` on `build/.lock` from choosing entries until they are done, and gc needs it alone. A run that starts during gc waits for it.

## 7. Execution
- **Planning.** `need` plans deps recursively in the calling thread. Plans are memoized per invocation by (kind, point). A request for a (kind, point) already being planned waits for it, and a dependency cycle is an error. Top-level requests are planned in a thread pool. `c.value()` blocks its planning thread on the dep's future while execution continues. Nodes are registered by id; registering an existing id returns the existing node, so equivalent requests are deduplicated.
- **Executor.** A thread pool. A job starts when its resource demands fit within the capacities given to `Flow(resources=...)`; `-j N` sets `cpu`. Two are there without being declared: `cpu`, by default the machine's number of processors, and `ram`, its memory in GB. The flow code is the same on every machine, so another one that differs between them (licences) has to come from the environment: `{"vivado": int(os.environ.get("VIVADO_SEATS", 1))}`. A demand larger than the capacity is clamped, so the job runs alone, and a warning is printed.
- **Hold.** The capacities are per process. To share resources between processes (several `xflow` commands, checkouts or projects on one machine), give `Flow(resources=..., hold=fn)`. `fn(demand, label)` returns a context manager. pycrossflow enters it around each build the executor started and around each action's `run`, whenever the demand isn't empty.
  - `demand` is a copy of the rule's or action's declared `resources`, not clamped to the local capacity. `label` names the job as the `build` line does (`kind id12 Point(...)`, or `action Point(...)` for an action).
  - A build enters it under its store lock, once it knows it must build: after the check for an entry another process just finished, and before its out dir is prepared and `build` is printed. The time spent waiting isn't part of the build's time. Fresh and reused results, and dry runs, never enter it.
  - It may block until the resources are free, and it holds them until the run returns, whether or not the run failed. While a build waits, it still counts against the process's own capacities. Executor threads call it concurrently, so it must be thread-safe.
  - If entering it raises, the build fails (`hold raised ...`), its dependents are blocked and independent work continues; an action raises.
  - pycrossflow ships no pool. One example is a set of `flock`ed slot files in a shared directory: the kernel drops the locks of a process that dies, so no slot leaks.
- **Keep going** by default: independent work continues after a failure. A summary is printed at the end, with exit code 1 on any failure. A failure also prints the last 20 lines of the job's `crossflow.log`.
- **Output.** Progress, warnings and summaries go to stderr. While jobs run, the CLI points file descriptor 1 at stderr, so output from tools or libraries can never mix into result tables or `--json`. What Python code prints inside a job goes to its `crossflow.log` (§4.4); pycrossflow's own messages still go to the terminal.
- **Interrupts.** Ctrl+C ends the CLI with exit code 130 and a one-line message. Unfinished out dirs have no `result.json` and are rebuilt next time.
- The executor is an internal interface (`submit(job) -> Future`), so Slurm or remote backends can be added later. v1 ships local execution only.

## 8. Interfaces

### 8.1 Project file
The project is a file `crossflow.py` or a package `crossflow/` (`crossflow/__init__.py`). It is found by walking up from the current directory (the nearest wins), or given with `-f PATH`. It is imported as module `crossflow` and must define a module-level `flow = Flow(...)`. The project root is the directory containing it. `flow.root` is that directory already while the project imports: `Flow()` takes the folder its caller's top-level package is in (for `crossflow/`, its parent), or the caller's own folder if it isn't in a package.
- A package's submodules are all imported when it loads, so rules and actions can live in modules by area without an import list.
- `load()` first evicts the modules the previous `load()` imported, except those from the Python installation (stdlib, site-packages), so loading again in one process sees edits and environment changes.

### 8.2 CLI
```
xflow get KIND [ASSIGN ...] [--dry] [--stale auto|reuse|rebuild] [--rebuild [K1,K2]] [-j N] [--link DIR] [--json]
          [--workers M1,M2] [--on M1,M2 [--detach]]   # results from other machines, and builds there (§8.5)
          [--hub HOST:PATH]        # heavy results shared with others (§8.5)
xflow show KIND [ASSIGN ...] [-v] [--part PART ...] [--json] [--explorer]
                                 # id, fp, status, reads, input files, fields, dep tree
xflow do ACTION [ASSIGN ...] [--dry] [--stale ...] [--rebuild ...] [-j N] [--workers ...] [--on ...]   # §4.8; one point
xflow ls [-v] [--json]           # groups, params, kinds, rules and actions by module, resources
xflow ls --stored [KIND ...] [--status S1,S2] [--json]   # stored artifacts by kind: point, fresh/outdated/stale
xflow check [KIND ...] [--json]  # absolute paths left in stored results; exit code 1 if there are any
xflow gc [--on M1,M2]            # mark-and-sweep (§6), here or on those machines
xflow gc --hub HOST:PATH --days N   # remove what nobody has used for N days from a hub (§8.5)
xflow runs [M1,M2] [--stop RUN | --log RUN] [--json]   # what was started with --on (§8.5)
```
Output is meant for reading:
- Listings are tables whose columns line up. On a terminal too narrow for them, the last column (free text) is cut first, then the widest others, marked `…`. Output that isn't to a terminal is never cut.
- On a terminal, output is styled: section headers, labels (bold), main values (highlight colour), the rest dim, statuses by tone. `NO_COLOR` turns that off and `FORCE_COLOR` forces it. `XFLOW_HEADERS=magenta|underline|bar|caps` picks the section header style (default: `magenta`).
- `show` and `ls` shorten long values (`[1534 entries: …]`, `{12 keys: …}`), and `show` only counts input files beyond 12, saying which values it shortened. `-v` shows everything.
- `show --explorer` opens each point's store folder in the system's file explorer: the fresh entry, else the latest built. That's at most 5 windows, so a bigger sweep must be narrowed. Unbuilt points, and sessions without a display, are errors that give the command to build, or the folder's path.
- `ls --stored` lists every stored artifact (the latest entry of each id) by kind: its point, status and build time. Statuses come from a dry plan of the stored points, so nothing is built. An entry the flow no longer produces at its point (its kind, keys or rule changed) is `orphan`, with the reason. `KIND ...` and `--status` narrow the list, and `--json` gives it as JSON.
- `check` searches the latest build of every stored artifact (or of the given kinds) for absolute paths: in its fields, and in the files of its own that they point to (a directory: everything below it). It looks for paths into the project, the store and the home directory, for symlinks to absolute targets, and for `Path` fields pointing outside the project. `/nix/store/...` is fine, being the same everywhere. Files no field points to, logs among them, aren't part of the result. Compressed files (a zip, such as a Vivado checkpoint) can't be searched; they are counted, and `--json` names them. Not every finding does harm: debug info in an ELF names its sources, too.
- `show` lists a build's absent fields (§5.3) among its fields, marked as not in this build, and `--json` gives them as `absent`.
- `show --part PART` prints one part in full: `point`, `rule`, `id`, `fp`, `status`, `path`, `reason`, `reads`, `files` (hash, then file), `fields` or `deps`, or one value, `reads.KEY` or `fields.NAME`. Lists come one entry per line and dicts as aligned rows. With `--json`, the parts (or everything) come as JSON.
`ASSIGN` forms:
- `group=variant`: select a variant; `group=a,b` sweeps.
- `key=v`: parsed according to the field's declared type (str fields take the raw text). For scalar fields, `key=a,b,c` sweeps; list and dict fields take one JSON value and are never split.
- `key=*`: sweep over the whole domain of a group or `Axis` field.
- `key:=JSON`: one literal JSON value, never split.

Several sweeps form a cartesian product. Every point is validated (§3.3) before planning starts. Output is one row per requested point, showing only the swept keys, the status and the path.
- `--dry` shows the node graph with statuses and planned actions (`use`, `reuse`, `build`, `skip`; §5.3) without building.
- `--link DIR` symlinks each result's out dir to `DIR/<k=v,k=v>` (swept keys only; `/` in values replaced by `_`).
- `ls --json` prints `flow.describe()`.

Exit codes: 0 success (n/a and infeasible results included); 1 a build failed or was blocked, an action did not run or raised, or `check` found something; 2 a usage or configuration error, before anything is built; 130 interrupted.

### 8.3 Python API
```python
import pycrossflow
flow = pycrossflow.load()                     # finds crossflow.py, returns its Flow
r = flow.get(Cycles, {"cpu": PicoRV32, "sw.bench": "coremark"})   # Cycles instance; builds if needed
rows = flow.sweep(Cycles, {"sw.bench": "*", "cpu.icache": [1024, 2048]})  # [(Point, Cycles | Outcome)]
g = flow.plan(Cycles, {...})                  # dry run: nodes with statuses; g.rows: (point, node | None, result | Outcome)
flow.do("program", {"target": "arty_a7"})     # run an action (§4.8); dry=True returns its Plan
d = flow.describe()                           # the whole flow as JSON-compatible data
```
The package ships `py.typed`. Its public API is typed for static checkers (pyright/Pylance, mypy): `@flow.config` returns the class it is given, `c.need(Kind)` returns a `Kind`, and `sh(..., capture=True)` returns `str`.

These methods take the same options as the CLI, as keyword arguments (`stale=`, `force=`, `renew=`, `jobs=`). `Outcome` has `.status` and `.reason`. `flow.plan()` returns a `Plan`: a list of nodes, dependencies first, with `.rows` giving every requested point's result or Outcome, including n/a and failure reasons.

### 8.4 Suggested layout
```
pycrossflow/__init__.py   public API re-exports
pycrossflow/config.py     Group, Params, Axis, variants, validation, Point, flattening, views, hashing
pycrossflow/rules.py      Artifact, rule registration, selection, plan context, Dep, outcomes
pycrossflow/engine.py     planning, ids/fps, policy, scheduler, sh
pycrossflow/store.py      layout, locks, (de)serialization, gc
pycrossflow/flow.py       Flow object, project loading, Python API
pycrossflow/helpers.py    helpers for project code the core doesn't use (tool_version)
pycrossflow/cli.py        argparse front end (entry point `xflow`)
pycrossflow/share/        other machines (§8.5) and `xflow check`; loaded only when a command needs it
tests/  examples/cpu_sweep/
```

### 8.5 Several machines
A command can use other machines' stores, build on another machine, and share heavy results with other people. It says so itself, with `--workers`, `--on` and `--hub`; the project doesn't know about machines. Without these options nothing here is loaded or changes anything.

**Assumptions.** Every machine has a checkout of the project with the same sources and flow code, the same pycrossflow version and the tools, and could run every rule. Paths may differ. The machine where the command runs has SSH access (keys, no password) to the others and does all copying; they never contact each other or it. They need `sh`, `tar` and `flock` (util-linux or busybox).

**Naming one.** `HOST:PATH` is a checkout on `HOST`, whatever `ssh HOST` reaches. `HOST` alone means the same place below the home directory as here. A `PATH` with a slash is another checkout on this machine, and `.` is this one. The store there is its `build/`, or `$CROSSFLOW_STORE` as a login sets it.

**`--workers M1,M2`** fetches results of `heavy` rules rather than build them. Before such an artifact is built here, and before any of its inputs is, each machine is asked for exactly this (id, fp).
- Only a finished entry with this fp counts. Outdated and stale ones are never taken from elsewhere. An exact result there is preferred to reusing an outdated or stale one here.
- One that is being built there is waited for.
- The entry is copied into this store with `tar` into a temporary folder, then renamed, so it is there completely or not at all. A broken connection is retried for 10 minutes. Entries that its fields or files name (§6) and that are missing here come along.
- If it holds absolute paths of the other machine that don't exist here, a warning names the first (`xflow check` lists them all).
- A machine that can't be reached is left out, with a warning.
- Everything else is built here. Kinds named by `--rebuild` are, too.

**`--on M`** has everything that is missing built on the machine `M`, then fetches what was requested (and what that points to). Nothing is built here. `M` is also asked for results, first of all.
- **Same sources.** `M` first plans the same points without building. If an fp differs from the one here, the command ends with exit code 2 and names the first difference: a file, a parameter, a rule's code. Undeclared inputs aren't noticed, as on one machine (§5.2).
- **Inputs.** `heavy` results that are here, or on one of the `--workers`, are sent to `M`. Small ones are built there. Outdated and stale builds that this machine reuses are sent and reused there, so that both compute the same fps; `M` never reuses such builds of its own.
- **The run** there is a process of its own, with the capacities, `hold` and store of `M`, that outlives the command. Its output is shown here, each line with the machine's name. If the connection breaks, the run goes on and the command joins it again (for up to 10 minutes). Giving the same command again joins a run that goes on, too. Ctrl+C stops it, unless somebody else started it.
- `--detach` starts the run and doesn't wait. The same command without it shows how it is going and fetches the result.
- `--dry` tells what would be fetched and built where, and whether `M` plans the same.
- An action's deps are built on `M`; the action itself runs here.
- **`--on M1,M2,...`** takes one of them for the whole command: the one that knows this run already; else the first, in the order given, whose capacities are free for the biggest build and where nothing waits; else the one with the least waiting. A machine that can't be reached or has other sources is passed over, with a warning.
- **`--on .`** makes it a run of its own on this machine. Nothing is copied.

**Sharing a machine.** Runs started with `--on` share the capacities of the machine they are on, whoever started them and from whichever checkout or project: each build waits until the `resources` its rule declares are free, in the order the builds came. A big one isn't overtaken, so it can't starve. This is on top of the flow's own `hold`. What is built without `--on` isn't counted. The queue is a folder of locked files, `/tmp/xflow-queue` (or `$XFLOW_QUEUE`, as set there): the kernel drops the locks of a process that dies.

**`xflow runs M1,M2`** (without a name: this machine) shows for each machine what is in use, the runs of this project (running, done or failed; who started them, when, and what they build) and the builds that are running or waiting, those of other projects included. `--log RUN` prints what a run says until it ends, `--stop RUN` ends it, also somebody else's. `RUN` can be shortened. `xflow gc --on M1,M2` cleans up the stores there, runs that ended included.

**`--hub HOST:PATH`** names a folder that several people's commands share (or a `PATH` on this machine, such as a mounted share). It is no checkout, and nothing of pycrossflow runs there: `sh`, `tar` and `flock` are enough. An empty folder becomes a hub when it is first used; any other is refused.
- **Fetching.** The hub is asked for `heavy` results like a worker is, before `--workers` and `--on`.
- **Giving.** The heavy results that a command used are on the hub afterwards, whichever machine built them: those that were here already, too, and with `--on` also those that stay on `M`. Entries that they name come along. Outdated and stale ones aren't given, nor those whose inputs changed while they were built (or that name such a one). Copying goes on beside the builds, one entry after another; the command ends when it is done. An entry is put in its place only once both ends say that all of it was copied. If that fails, it is a warning, and the same command tries again.
- **An entry never changes** once it is there. If two people built the same, the first one stays, also after `--rebuild`. The latest build of an id is each store's own affair; a hub has none.
- **Claims.** Before a command builds a heavy artifact it says so on the hub, and others who need it wait for it, being told who builds it and where. If the build fails or is stopped, one of them builds it. A claim is one command's. It holds for 10 minutes and is renewed while the command runs, so one left by a crash runs out; in the same checkout it isn't waited for at all. With `--detach` it is the checkout's and holds for a day, also if the run fails or is stopped, unless the same command is given again. Kinds named by `--rebuild` neither wait nor claim.
- **No deadlock.** With `--on` a command claims all that it is about to build there, or nothing: it waits first, then looks again at what is left. Without, it claims an artifact before it asks for its inputs, so whoever waits holds only claims on what is further up.
- **Cleaning.** `xflow gc --hub HOST:PATH --days N` removes the entries that nobody has used for `N` days: put there, fetched, or needed in a command with this `--hub`. Using an entry counts for those that it names, too. It waits for copies that are going on.
- **Access.** Everybody needs to write there: make the folder with `chgrp GROUP` and `chmod 2775`. What is put there may be written by the group. Whoever can write there can give everybody else a result, so share it only with people you would run code from.
- If it can't be reached, or stops working, the command goes on without it, with a warning.

**`$XFLOW_SHELL`** is put before the command that runs on `M`, for tools that come with an environment: `XFLOW_SHELL="nix develop ~/eda-flake --command"`. The command is started by the login shell, in the checkout, with the Python of the same virtual environment as here (its path relative to the project), or `python3` outside of one.

## 9. Patterns (not features)

### 9.1 Actors → filelist
Each actor is a variant of a group such as `Cpu`. One `Filelist` rule turns the selected variant into `top`, `files` and `defines`. Every tool backend (Verilator, Yosys, Vivado, SBY, Questa) consumes `Filelist`. N actors and M tools take N + M definitions.

### 9.2 Capabilities
A capability is an `Artifact` class with several providing rules, selected with `when=<variant class>`. The class's fields and methods are the interface, e.g. `Simulator.command(elf)`. Providers might be a Verilator model, an ISS, an FPGA board runner or gate-level sim. Consumers (`Cycles`, `Trace`) are written once. Golden-model cosim needs two capabilities: the DUT trace and the reference trace.

### 9.3 Contexts and variants
Contexts are groups whose variants may have no fields at all, so a rule's `when` names a class instead of comparing strings:
```python
@flow.config
class Exec(Group): pass
class Verilator(Exec, default=True): pass
class Iss(Exec): pass
```
The same works for `Verif` (`Bmc`, `Cosim`, `SelfCheck`). Variant knobs such as an implementation directive live in params.

### 9.4 Sweeps and aggregation
A sweep is a request over many points. An aggregation is an ordinary rule that `need`s many points via overrides and writes a table or plot.

### 9.5 Iteration
Timing closure, seed sweeps, BMC depth escalation and design-space exploration are each a rule whose plan loops over `c.value()` and decides.

### 9.6 Tool versions, seeds, hints
Tool versions live in a params class (`Tools.vivado = "2024.2"`), with a property for the binary's path relative to the install root (`Vivado/2024.2/bin/vivado`). A tool upgrade then changes exactly the ids of the rules that use that tool. The install root is a module constant or an environment variable that the rule joins in front (`XILINX / c[Tools].vivado_bin`): it isn't a config value, so it isn't tracked. A tracked value that holds an absolute path makes ids differ between machines, and between checkouts if the path is inside the project. To follow whatever is installed instead, make the version a derived value that asks the tool: `@property def questa(self): return tool_version("vsim", "-version")`. A rule that reads it, even as a bare `c[Tools].questa`, gets a new id when the tool changes. Seeds are ordinary params fields. Threads and verbosity are read with `c.peek`.

### 9.7 From pydesignflow
| pydesignflow | pycrossflow |
|---|---|
| `Flow` object | `Flow` object |
| Block class | variant classes of a group (what a component is) + rules (what can be made from it) |
| Block instance name (`systb_hello`) | point (`tb=sys sw.prog=hello`) |
| task method | rule function producing an artifact kind |
| `requires={'syn': '.synthesize'}` | `c.need(Netlist)` |
| `Result` object | `Artifact` subclass with declared fields |
| `build/<block>/<task>/` | `build/store/<id>/<fp>/` |
| explicit rebuild | `sticky=True` + `--rebuild KIND` |
| task with GUI or hardware side effects (`program`, `sim_rtl_questa`) | action (§4.8): `xflow do program` |

Rules are deliberately not methods of component classes. Keeping steps separate from components is what turns N components × M steps into N + M definitions.

## 10. Example crossflow.py
```python
from pathlib import Path
from pycrossflow import Flow, Group, Params, Axis, Artifact, sh, Infeasible

XILINX = Path("/opt/Xilinx")   # where it is installed: never part of an id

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
```
```
xflow get cycles cpu=turvo32,picorv32 cpu.icache=1024,4096 sw.bench='*' exec=verilator,iss
xflow get closed_bitstream target=nexys_video,arty_a7 impl.directive=Explore --dry
xflow get icache_sweep sweep.icache='[1024,2048,4096,8192]' --link results/
xflow show cycles sw.bench=coremark
xflow get cycles cpu.icahce=2048        # error before anything runs: did you mean cpu.icache?
```
In the first command:
- each `Elf` is built once per benchmark;
- a Verilator `Simulator` is built once per (cpu, icache);
- with `exec=iss`, the cpu and its cache are never read, so those `Cycles` are computed once and shared by every cpu/icache row.

`target=sky130` would make `closed_bitstream` n/a, not an error.

## 11. Non-goals (v1)
- Hermetic sandboxing
- Slurm and other schedulers; spreading one request over several machines
- Early cutoff on output hashes
- Planning cache across invocations
- Deep type checking of container elements
- GUI
- YAML/TOML loading (`crossflow.py` can load such files itself and use `Group.variant`)
- pydesignflow import shim

## 12. Implementation plan
Each milestone ends with its tests green. Tests use stub tools (small Python scripts or `sh` with `echo`/`cp`), never real EDA tools. They count run invocations to verify sharing.

**M1 Config.** `Flow.config`, `Group`/`Params`/`Axis`, variant collection and naming, load-time validation, properties, `Point`, flattening with `implies`, overrides, point validation, tracked views, canonical hashing.
Tests:
- an incomplete variant fails at load, naming the class and its missing fields;
- `abstract` is not inherited; snake_case names, `name=` and duplicate-name errors;
- `cpu.icahce` is rejected with `cpu.icache` suggested;
- `target.part` with `target=sky130` is rejected; type mismatches are rejected;
- selection precedence (explicit > implied > default); the implier wins; an `implies` conflict error; a selection cycle error;
- an override drops the old variant's fields; explicit sets survive a selection change;
- property values are recorded, and inner reads are not;
- hash stability.

**M2 Rules and planning.** `Artifact` (fields, validation, kind names, reserved names), `Flow.rule` with all `when` forms, selection, plan context, sealing of `c` and views, `NotApplicable`/`optional`, `files`, id computation, node registry, memoized concurrent planning.
Tests:
- projection: `Elf` has the same id across 4 icache values and both cpus;
- the id changes when a read value, a property value, `version`, a glob or a dep id changes, and not when an unread field changes;
- `when=Fpga` selection; `c[Fpga]` with `target=sky130` errors;
- n/a propagation and `optional`; ambiguity and unknown-kind errors;
- using `c` or a view inside run raises with a helpful message;
- run returning the wrong type raises;
- dependency cycle error.

**M3 Store and freshness.** Layout, locks, completion marker, artifact (de)serialization including paths, fp, statuses, stale policy (sticky, `--rebuild`), outdated entries, `latest`, infeasible caching, gc.
Tests:
- editing a source file → stale → rebuilt, but reused if sticky;
- downstream fp stays consistent under sticky reuse;
- `--rebuild KIND`, and a bare `--rebuild`;
- a code-only change → outdated → reused, dependents stay fresh;
- a field added to a kind is absent from old builds and fails loudly when read;
- infeasible results are cached and not rerun;
- crash debris is cleaned up;
- a stored result that no longer matches its class counts as missing;
- two processes requesting the same artifact build it once;
- gc keeps the reachable closure.

**M4 Execution.** Resource-aware pool, `sh` + logging, keep-going, `failed/`, blocking `c.value()`.
Tests:
- resource capacities are never exceeded (instrumented);
- a failure blocks only its dependents;
- the closure loop builds exactly seeds 0..k;
- deduplicated builds when the same artifact is planned concurrently.

**M5 CLI and API.** Typed assignment parsing (`=`, `,`, `*`, `:=`), up-front point validation, result tables, `--dry`, `--link`, `--json`, `show`, `ls`, `gc`; `pycrossflow.load`, `flow.get/sweep/plan`.
Tests: parsing per field type; end-to-end runs on the example.

**M6 Example and docs.** `examples/cpu_sweep/` mirroring §10 with stub tools, plus README (5-minute tutorial) and DECISIONS.md (every judgment call).
Acceptance:
- the first command of §10 runs end to end;
- `Elf` is built exactly once per benchmark;
- a second identical invocation does no work;
- the `cpu.icahce` typo fails before any build starts.

## 13. Quality bar
Python ≥ 3.11 with stdlib only at runtime, pytest for tests, type hints throughout, and docstrings on every public class and function. The core stays at ≤ 2300 lines, not counting the command line (`cli.py`, `term.py`), `share/`, tests and examples; a test checks it. When in doubt, leave it out and note it in DECISIONS.md.

## 15. Optional web UI
`xflow web [--host 127.0.0.1] [--port 8765] [--open]` serves a single-page UI and a JSON API for the project (`pycrossflow/web.py`, standard library only, loaded only by this command; it is not part of the core or its line budget).
- **Graph.** Every stored artifact (its `latest` entry), re-planned dry so it shows as fresh or stale, plus the points of *watched requests*. An artifact that is stored but no longer produced at its point shows as `orphan`.
  - A watched request is a `get ...` or `do ...` line planned or started from the UI. Watched requests are kept in `<store>/web.json`.
  - While a job runs, its artifacts show as `queued`, `running` or `built`; failures stay marked until the job is cleared.
  - Each node carries `uses`: `{key: [values]}` for the config it depends on, through its deps. That is every config read, the selected variant of each group whose fields it read, and the variant its rule's `when` selected (a read the id doesn't record). The UI filters and labels nodes by it.
- **Commands.** The UI sends `xflow` command lines, parsed by the CLI's own parser: `get`, `show` and `do` run as background jobs in the server process (`--dry` only adds a watched request); `ls` and `gc` return their text output as a finished job. Besides the CLI's text, a finished job carries a structured `result`:
  - `get` and `show`: a row per requested point, with its node id, status, reason, store entry and fields (long lists shortened). `show` also gives the reads, fp and planned action.
  - `do`: the action's dependencies and its work directory. An action's `logged()`/`sh()` output goes to `<store>/work/<action>/action.log`.
- **API.** `GET /api/describe`, `/api/state[?fresh=1]`, `/api/node?id=`, `/api/log?id=|job=&offset=`, `/api/file?path=`; `POST /api/command {line}`, `/api/unwatch {line}`, `/api/clear`, `/api/reload`.
- **Files.** `/api/node` lists which field values are paths (`paths`). `/api/file` shows a file or directory inside the project or its store in a browser tab, and refuses anything else (403). Text is shown as plain text and directories as lists of links. HTML, SVG and XML are sandboxed, with no scripts and no access to the API.
- **Planning in the background.** No request waits for a plan, and planning holds no lock that commands need. A planner thread plans the stored and watched nodes. `/api/state` answers at once from the last plan, adding `planning: true` while a new one is under way. Before the first plan, it lists the stored artifacts with status `checking`.
  - The planner re-plans when the watched requests change (planned on the last plan's engine, so only new nodes cost anything), a job finishes, the project is reloaded, or `fresh=1` is passed.
  - While no job runs, it also re-plans when the store or the last plan's input files (or the directories holding them) change. It checks by `stat` at most every 10 s while the page polls. Builds from a terminal and edited inputs show up that way. New files in new directories may need a refresh.
  - `/api/state` carries an ETag. An unchanged state is answered with an empty 304, and JSON is gzipped for browsers that accept it.
- The page is built from `webui/` (npm) into `pycrossflow/webui/` and committed, so installing pycrossflow needs no npm. The server listens on localhost by default, because the API can run any rule of the project.

## 14. Changes in v0.3
v0.3 addresses what porting an existing FPGA project's flow to v0.2 exposed (`PLAN-v0.3.md`):

- actions, rules without an artifact (§4.8): `@flow.action`, `xflow do`, `flow.do()`;
- tool output: `logged()` and `job_log()` (§4.4); results-only stdout, failure log tails, exit 130 on Ctrl+C (§7);
- `flow.plan().rows`, `c.files(optional=)` and normalized paths, `CommandFailed.returncode`/`.output`, `uses=` (§4.2–4.4, §5.2, §8.3);
- `flow.describe()` and `xflow ls --json`; `ls` groups rules and actions by module (§8.2–8.3);
- multi-module projects: rules named after their function, package projects with auto-imported submodules, reloading `load()` (§4.2, §8.1).

The line target grows from ~1800 to ~2050. The plan estimated ~1970; actions took ~110 lines instead of ~75, and a trim pass would have cost readability or error-message quality, which §1 counts as part of the design.

**Upgrading from 0.2.** Rule names lose their module prefix (`crossflow.syn` → `syn`), so every rule without an explicit `name=` gets a new id once: existing store entries show as missing, sticky ones included. To keep a rule's entries, give it `name="crossflow.<function>"`. Nothing else breaks: `flow.plan()` still returns a list of nodes.
