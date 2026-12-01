# pycrossflow v0.3 plan

v0.3 addresses the problems that porting the RISC-V Lab flow
(github.com/tub-msc/rvlab) to v0.2 exposed. That port isn't part of this repository; paths
like `../rvlab-crossflow` below refer to it. Each item below gives the problem as it showed up in
the port, the proposed change with its API, the spec sections it touches, and an estimate in
core lines.

Status: implemented in v0.3.0, with the recommended option for each decision at the end.
Deviations are recorded in DECISIONS.md (64–78), notably the line budget (~2050 instead of
~1970) and how `load()` chooses which modules to reload.

## Goals

1. Interactive steps (GUIs, programming hardware) become part of a flow; no more
   project-side `actions.py`.
2. Output from external tools, including notcl sessions, lands in the job's `crossflow.log`.
   Nothing ever corrupts `xflow` result output.
3. Fix the small API gaps the port had to work around.
4. Make multi-module projects safe: an index file plus rule modules by area, or a package.
5. Keep the core small. The budget grows from ~1800 to ~1970 lines (decision 2).

## Work items

### A. Actions: steps that build nothing (priority: must)

**Problem.** rvlab has five kinds of interactive steps:

- simulation GUIs;
- RTL elaboration in the Vivado GUI;
- slack analysis;
- programming the FPGA;
- running software on the board.

None produces an artifact, and caching any of them would be wrong. The port needed a
122-line `actions.py` with its own argument parsing, one-point check and dry-run printing, and
it used the internal `Engine` to report why a request was n/a.

**Change.** An action is a rule without an artifact. It is declared and planned like a rule,
but run differently:

```python
@flow.action(when=None)                  # name: function name, or name=
def program(c):
    bit = c.need(Bitstream)              # same plan context: need, value, files, skip, overrides
    def run(work):                       # work: <store base>/work/<name>/, emptied first
        with Vivado(cwd=work) as t:
            ...
    return run
```

```
xflow do program
xflow do sim sw=minimal stage=pnrtime
xflow do sim sw=minimal --dry            # plan of what would be built first
```

From Python: `flow.do("program", {...}, **opts)`.

**Semantics.**

- **Planning and deps** work exactly as for rules. That includes `when`, n/a reasons,
  sealing and dynamic deps.
- **Deps are built first,** with the normal engine and freshness policy.
- **`run(work)` runs in the main thread once deps are built.** It is not resource-scheduled,
  because it is attended. It has a TTY and can use `interact=True` notcl sessions.
- **Nothing is stored and nothing is hashed.** Reads aren't tracked into an id. The return
  value is ignored, and an exception gives exit code 1.
- **Exactly one point.** A sweep is an error: "an action takes one point, got 9 (swept: sw)".
- **Actions are not dependencies:** `c.need()` can't name one.
- **`xflow ls` lists actions.**
- **`gc` clears `work/`.**

**Spec changes.**

- §1.1: two concepts become "rules (with or without an artifact) and points". Actions are
  rules whose result is a side effect.
- §4.2: add `flow.action`.
- §8.2: add `xflow do`.
- §8.3: add `flow.do`.
- §6: add the `work/` directory.

**Estimate:** ~75 lines (decorator ~20, engine and `Flow.do` ~30, CLI ~20, `ls` ~5).

**Tests.**

- An action's deps are built before it runs, and its `run` executes in the main thread.
- A second `do` runs `run` again but rebuilds nothing.
- `--dry` builds nothing and prints the plan.
- A sweep, an n/a action and an unknown action name each give the right error (unknown
  names with a suggestion).
- Sealing works in actions.
- `c.need(action)` is rejected.

### B. Tool output goes to the job log, never into results (priority: must)

**Problem.** notcl starts the tool with `Popen` inheriting stdout, and the tool echoes its
commands there. The toy experiment showed three effects:

- parallel sessions interleave on the terminal;
- `crossflow.log` stays empty;
- `xflow get --json` output became unparseable.

The same happens with any library that spawns tools itself.

**Change.**

1. **While jobs run, the CLI points file descriptor 1 at stderr** (`os.dup2`), and restores
   it before printing tables or JSON. Stray output can then never corrupt results. The
   Python API is unaffected. (~10 lines)
2. **`pycrossflow.logged(cmd) -> list[str]`.**
   - Inside a job, it wraps a command line so that the process's stdout and stderr are
     appended to the job's `crossflow.log`:
     `["sh", "-c", 'f=$1; shift; exec "$@" >>"$f" 2>&1', "sh", <log>, *cmd]`.
   - Outside a job (actions, the REPL) it returns `cmd` unchanged.
   - This is meant for launchers that don't go through `sh()`. For notcl, it is a one-line
     change to `cmdline()`, for example `return logged(["vivado", "-mode", "tcl", ...])`.
   - Redirecting stdout this way is safe for notcl, which talks to the tool over named pipes
     (`NOTCL_PIPE_*`), not stdin/stdout. That needs confirming with `tclsh` in the tests.
   - (~8 lines)
3. **`pycrossflow.job_log() -> Path | None`** makes the contextvar `sh()` already uses public,
   for Python code that wants to write to the log. (~3 lines)
4. **On failure, the last 20 lines of the job's `crossflow.log` go to stderr** under the
   `FAILED` line. Today only the path is printed. (~6 lines)

**Upstream, optional.** A `stdout=` argument on notcl's `TclTool` would make item 2
unnecessary for notcl users.

**Spec changes.** §4.4 gains `logged` and `job_log`. §7 says the CLI keeps stdout for
results only.

**Estimate:** ~27 lines.

**Tests.**

- Three parallel notcl `tclsh` jobs whose launcher uses `logged()`: `--json` output parses,
  each job's `crossflow.log` contains its own session's echo and output, and the terminal
  (stderr) shows only progress.
- A job that prints to stdout directly from Python doesn't corrupt `--json`.
- A failure shows the log tail.

### C. Interrupts (priority: must)

**Problem.** Ctrl+C prints a raw `KeyboardInterrupt` traceback. Otherwise the behavior is
correct: tools die with the process group, and half-built directories are rebuilt next time.

**Change.** The CLI catches `KeyboardInterrupt` and prints "interrupted; unfinished builds
are discarded on the next run", then exits with 130. Job threads stay daemon threads, so
nothing hangs. The Python API is unchanged.

**Estimate:** ~5 lines.

**Test.** A subprocess `xflow` gets SIGINT to its process group during a running job. It
exits with 130, prints no traceback, and the next `--dry` reports `missing`.

### D. Small API fixes (priority: must)

| problem in the port | change | lines |
|---|---|---:|
| `flow.plan()` returns nodes only, so n/a and failure reasons were reachable only through the internal `Engine` | `flow.plan()` returns a `Plan`: a list of nodes (unchanged behavior) with an added `.rows`, a list of `(point, node or None, result or Outcome)` like `Engine.run` | ~12 |
| `c.files()` warns on every empty pattern, so optional patterns needed workarounds (`*.[Sc]`, declaring a whole directory) | `c.files(*globs, optional=False)`: with `optional=True`, empty patterns don't warn. This mirrors `c.need(optional=True)`. | ~3 |
| `c.files()` returned paths containing `..` for patterns outside the root, so the port normalized them itself | return normalized absolute paths (`os.path.normpath`) | ~1 |
| lint findings are data, but `sh()` raises on nonzero exit, so the port called `subprocess` directly | `CommandFailed` gains `.returncode` and `.output` (captured stdout, if any): `try: sh(...) except CommandFailed as e: rc = e.returncode` | ~4 |
| helper code isn't hashed: `vivado_reports()` and rvlab's `tools/questasim.py` (vlog/vsim options) can change without making anything stale | `@flow.rule(..., uses=[vivado_reports, questasim])`: the AST-normalized source of each listed function, class or module joins the rule's code hash (the fp; the id is unchanged) | ~10 |

**Spec changes.** §4.2 adds `uses`. §4.3 adds `optional` for `c.files`. §4.4 adds the
`CommandFailed` attributes. §8.3 changes the `plan` return value.

**Tests.** One or more per row, including: editing a module listed in `uses=` changes the fp
of exactly the rules that list it, and their dependents.

### E. Machine-readable flow description (priority: should)

**Problem.** rvlab's docs render the whole flow with `.. designflow:: flow`
(`pydesignflow.sphinx_ext`). pycrossflow has only the text output of `xflow ls`.

**Change.** `xflow ls --json` (and `flow.describe()`) returns one structure:

- groups, with their variants, fields, defaults and docstrings;
- params, with their fields and domains;
- kinds and their fields;
- rules, with `when`, `sticky` and resources;
- actions;
- resources.

The text `ls` is rendered from the same structure, so it costs little extra. A Sphinx
directive can then be a ~60-line extension outside the core, maintained separately and not
counted against the budget. It isn't part of v0.3.

**Estimate:** ~25 lines.

**Test.** The structure round-trips through JSON and covers the example project completely.

### F. Multi-module projects (priority: must)

**Problem.** Splitting the rvlab rewrite into an index (`crossflow.py`: parameter space and
kinds) plus rule modules by area (`rules/*.py`) showed four problems. Each was checked in a
scratch copy:

1. **Default rule names are `module.qualname`, and ids contain them.** The split changed
   every id, so moving a rule between files means rebuilding everything, Vivado included.
   Because the ids change (not just the fps), `sticky` doesn't help.
2. **Rules register as a side effect of importing their module.** A module nobody imports
   silently loses its rules. With the XSim rule in an unlisted module, `simulator=xsim`
   became n/a with exit code 0.
3. **`load()` re-executes only the project file.** Rule modules cached by an earlier load
   in the same process don't re-register on the new `Flow`, which affects tests, notebooks
   and long-running API sessions. Two of rvlab-crossflow's checks failed until the test
   fixture evicted the modules.
4. **The project file must be `crossflow.py`.** A package needs a one-line shim.
   (pydesignflow accepts `flow/__init__.py`.)

**Change.**

1. **The default rule name becomes `fn.__qualname__`.** Names are already checked for
   uniqueness. `name=` still overrides the default.
2. **A project may be a package:** `crossflow/__init__.py`, found by walking up like
   `crossflow.py`, and imported as module `crossflow`. `load()` then imports every
   submodule of the package (`pkgutil.walk_packages`) before building the schema, so a rule
   module can't be forgotten. For a single file, the explicit import list stays the
   project's responsibility.
3. **`load()` first evicts from `sys.modules` every module whose file lies under the
   project root,** then imports.
4. **`xflow ls` groups rules (and actions) by module,** which shows the layout.

**Compatibility.** Item 1 changes the id of every rule that has no explicit `name=`, once.
Existing artifacts then show as `missing`. That includes sticky ones, because the ids change.
The "upgrading from 0.2" note gives two options:

- add `name="crossflow.<fn>"` to rules you want to keep;
- accept one rebuild.

**Spec changes.**

- §4.2: the `name` default.
- §8.1: package projects, auto-imported submodules, reloading.
- §8.2: `ls` groups by module.

**Estimate:** ~15 lines.

**Tests.**

- Moving a rule to another module keeps all ids.
- In a package project, a submodule is registered without being imported anywhere.
- Loading twice in one process, with an env-dependent constant changed in between, uses
  the new value in every module.
- `crossflow/__init__.py` is found from a subdirectory.

## Not in v0.3

These are in the backlog, mostly from DECISIONS.md under "Proposed":

- persistent file-hash cache: a full-matrix dry run of rvlab takes 1.7 s, so there is no need
  yet;
- `--fail-fast`;
- fair scheduling without backfill starvation;
- per-call re-evaluation of `Axis` domains;
- a deeper `--dry` through dynamic deps;
- `gc --dry`;
- a warning for skipped implies;
- actions over sweeps;
- reusable library flows (for example one Vivado/QuestaSim flow shared by several courses): they would need namespacing of kind names and config keys, and a way to tell a library which kinds to consume. That's a bigger design question;
- a Sphinx extension in the core;
- streaming tool output live (`-v`): `tail -f` on `crossflow.log` covers it once B is done.

The editable-install shadowing seen in `shared/` (a directory named `pycrossflow` in the
working directory hides the installed package) is a setuptools behavior. It gets a note in the
README, recommending `editable_mode=compat`, not code.

## Milestones

Each milestone ends with its tests green and a commit, as in v0.2.

1. **M1 Output and interrupts (B, C).** notcl and `tclsh` become test-only dependencies;
   the tests skip if `tclsh` is missing.
2. **M2 API fixes and multi-module projects (D, F).**
3. **M3 Actions (A).**
4. **M4 Describe (E).**
5. **M5 Port and acceptance.** Move rvlab-crossflow to v0.3:
   - turn `crossflow.py` plus `rules/` into a package: `crossflow/__init__.py` as the index,
     with the area modules beside it;
   - drop the `rules.rule()` naming wrapper and the test fixture's module eviction;
     all ids must stay the same;
   - delete `actions.py`; its five steps become `@flow.action`s in their area modules
     (`sim` → `sim.py`; `elaborate`, `slack` and `program` → `fpga.py`; `run` → `software.py`);
   - `lint` uses `CommandFailed.returncode`;
   - the `files()` helper uses `optional=` and drops `normpath`;
   - the Vivado/Questa/XSim launchers go through `logged()`, via one-line subclasses in
     `crossflow.py`, so rvlab's tools stay unchanged;
   - `syn`, `pnr`, `questa_lib` and the sim rules declare `uses=`.

   Acceptance:
   - all 132 pydesignflow-equivalence checks still pass;
   - `xflow do sim sw=minimal --dry` and `xflow do program --dry` show the expected plans;
   - the notcl output test passes;
   - Ctrl+C exits with 130;
   - editing `../rvlab/flow/tools/questasim.py` (on a copy) makes exactly the QuestaSim
     library and simulation steps stale;
   - COMPARISON.md is updated with the new sizes.
6. **M6 Docs.** Update SPEC.md to v0.3 (sections listed per item), README, and DECISIONS.md.
   Add a short "upgrading from 0.2" note: `flow.plan()` is backward compatible, and nothing
   else breaks.

## Budget

| | lines |
|---|---:|
| v0.2 core today | 1796 |
| A actions | +75 |
| B output | +27 |
| C interrupts | +5 |
| D API fixes | +30 |
| E describe | +25 |
| F multi-module projects | +15 |
| **estimate before trimming** | **~1973** |
| trim pass (rendering `ls` from `describe()`, merging `_add_group`/`_add_params` validation, cli table code) | −30 to −60 |
| **expected v0.3** | **~1915–1945** |

The rvlab port, now split into an index and rule modules (742 lines), should shrink to
about 680:

- `actions.py`'s scaffolding goes away (argument parsing, the one-point check, dry-run
  printing: ~60 lines);
- the five action bodies (~60 lines) move into their area modules;
- ~8 lines of `logged()` launcher subclasses are added;
- the `rule()` naming wrapper (~10 lines) is no longer needed.

## Decisions needed

1. **Actions in the core (recommended) or not.**
   - In the core: it adds a third user-facing concept (framed as "rules without an
     artifact"), for about 75 lines.
   - The alternative is to keep actions project-side and ship only D's `Plan.rows`. Then
     every project keeps re-implementing the same ~90 lines of scaffolding, without
     `xflow ls` or `--dry` integration.
2. **Line budget.** Raise the target in §13 from ~1800 to ~1970 (recommended). Staying at
   1800 means dropping E and `uses=` *and* trimming ~120 lines. That would cost error-message
   quality, which the spec treats as part of the design.
3. **notcl.**
   - If you can change notcl, a `stdout=` option on `TclTool` is the cleaner fix for B,
     and `logged()` becomes a fallback for other launchers.
   - If not, `logged()` is the fix.

   Either way, B.1 (keeping stdout clean while jobs run) stays.
4. **Default rule names (F.1).**
   - Recommended: the bare function name (`qualname`). Moving rules between modules is then
     free forever, at the price of one id change for existing v0.2 projects.
   - The alternative is to keep `module.qualname` but strip the project's own package
     prefix. Single-file v0.2 projects (`crossflow.x`) would keep their ids, but a rule
     moved into a sibling module (`crossflow.sim.x`) would still change its id. That only
     postpones the problem.
