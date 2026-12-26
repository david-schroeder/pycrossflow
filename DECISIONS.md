# Decisions

These are the judgment calls made while implementing SPEC.md v0.2. Where the spec was
ambiguous, the simplest option consistent with §1 was chosen. Things that seemed missing
but weren't built are listed under [Proposed](#proposed).

Decisions are numbered in order and never renumbered. The optional web UI, on the `webui`
branch, numbers its own W1, W2, …: a plain number is always one of these, a W-number
always the web UI's, however many decisions either side adds.

## Configuration (§3)

1. **A group root is not a variant.** Only its subclasses are variants. `default=` or
   `abstract=` on a root raises at load.
2. **Variants are collected through `__init_subclass__`**, into a list on the root, not
   through `__subclasses__()`. The list holds strong references, so variants created with
   `Group.variant()` don't disappear. Declaration order becomes the order of the group's
   domain (`group=*`, `c.values`, `xflow ls`).
3. **Reserved field names** are `implies`, `variant` (which would shadow `Group.variant`) and
   names starting with `_`. The class keywords `name`, `default` and `abstract` are not
   attributes, so they stay usable as field names.
4. **Bare `list` and `dict`** are accepted as annotations next to `list[...]` and
   `dict[str, ...]`.
5. **Shallow type check.**
   - `bool` is rejected where `int` or `float` is declared.
   - `int` is accepted for `float` and is not converted.
   - Container elements are not checked (§11).
6. **A key's type comes from the first variant that declares the field.** This matters only
   when two variants declare the same field with different types. The type is used to check
   explicit sets and to parse CLI values.
7. **A group may have no variants.** Reading its fields then fails with "no variant of `g`
   selected".
8. **`implies` is a plain class attribute.** It is inherited and overridden, never merged.
   - Group keys in it may name a variant by name or by class.
   - It is validated at load: keys exist, variant names exist, value types match.
9. **"Ordered by implication"** is the transitive closure of the relation "V's `implies`
   selects W, and W is selected". The rule from §3.4 (the more specific implier wins; two
   unordered impliers that disagree raise an error naming both) applies to implied
   **selections** as well as to implied values.
10. **Implied values for keys that aren't valid under the resolved selection are skipped
    silently.** Example: a preset implies `cpu.icache`, but the user explicitly selects a CPU
    without that field. The explicit selection wins, as in step 1 of §3.4.
11. **Selection cycles.** Fixpoint iteration stops with an error when a selection state
    repeats. The message names the groups that keep changing.
12. **Overrides (§3.6).**
    - Explicit sets inherited from the base point are dropped silently when the new selection
      makes their key invalid ("fields of a replaced variant disappear").
    - Sets given in the same override are validated strictly.
    - Points built from the CLI or API are always validated strictly.
13. **`Axis` callables are evaluated at most once per loaded `Flow`,** under a lock. That is
    once per CLI invocation; a long-lived Python session keeps the first result.
14. **Derived values (§3.5).**
    - The property runs on an instance created with `object.__new__` (no `__init__`), whose
      `__dict__` holds every field of that namespace.
    - The result is cached per flattened config.
    - It must be JSON-serializable, because it enters ids. `Path` values are hashed as
      strings.
15. **Values read from a config are deep copies** when they are containers, so a plan can't
    corrupt the memoized config.
16. **`c[Cls]` reads resolve against the selected variant.** `c[Target].part` works when the
    selected target has `part`. Views are read-only.
17. **Suggestions** come from `difflib` (cutoff 0.6, up to 3 matches). One message can name
    several candidates: `did you mean 'cpu.icache' or 'sweep.icache'?`.
18. **Points** are compared and hashed by the canonical JSON of (selections, sets).

## Rules and planning (§4)

19. **Code hash.** It is the hash of `ast.dump` of the rule function with its decorators
    removed.
    - Comments and formatting don't make artifacts stale. Docstrings do, because they are
      part of the AST. (Since 0.5 they don't, and code changes make builds outdated, not
      stale: 85.)
    - Changing `resources=` or `sticky=` doesn't make artifacts stale.
    - When the source is unavailable, the marshalled code object is hashed instead.
20. **`version`** defaults to `0` and may be any JSON value.
21. **`when` is checked at registration.** Each item must be a `Group` subclass or a
    callable. Any other class raises. A variant-class `when` on a group with no selection
    raises ("no variant of `g` selected"), and the request is reported `failed`.
22. **Rule names must be unique,** and each resource a rule names must be declared in
    `Flow(resources=...)`. Both are checked when the rule is registered, with suggestions.
    The `cpu` capacity defaults to `os.cpu_count()`.
23. **NotApplicable reasons are chained** as they propagate through `c.need`:
    `needs bitstream: no rule for bitstream applies ...; candidates: implement (when=Fpga)`.
24. **New status `blocked`.** §4.6 says dependents of a failure "are blocked". Dependents of a
    dep whose *plan* or *build* failed get status `blocked`, with the cause in the reason. Both
    `failed` and `blocked` give exit code 1.
25. **`Infeasible` raised during plan is not cached.** This happens when `c.value()` returns
    an infeasible artifact. The request is infeasible, but only `Infeasible` raised by `run`
    is cached, as §4.6 specifies. The dependency itself is cached, so re-planning is cheap.
26. **Artifact errors are `TypeError`** (missing, unknown or mistyped fields), since they are
    keyword-argument errors.
    - The field accessor is the module function `pycrossflow.rules.fields(a)`, so no
      attribute names beyond `out` and `meta` are reserved.
    - `meta` is a property that reads `meta.json`.
    - Two artifacts are equal when they have the same class and the same field values.
27. **`c.files()`** returns absolute paths, of files only (directories are skipped). Patterns
    may use `**`. File hashes are keyed by the path relative to the root. A pattern that
    matches nothing prints a warning on stderr.
28. **One invocation is one `Engine`**: a CLI command, or one `get`, `sweep` or `plan` call.
    Plans are memoized per engine.
29. **Cycle detection also covers cross-thread cycles.** When thread A waits on a plan that
    thread B owns, the engine follows a waits-for chain. A cycle across planning threads
    raises instead of deadlocking.
30. **Unexpected plan exceptions** (anything that isn't a pycrossflow error) print their
    traceback once, at the point where they are raised.
31. **Planning comes first, then execution.** All requested points are planned in a thread
    pool of at most 32 threads before the graph executes. Only `c.value()` builds during
    planning.

## Identity, freshness, execution (§5, §7)

32. **Freshness is decided per node once all its deps are decided.** The fp is computed at
    that moment. A dry run makes the same decisions without building. For a dep that would
    be built, its input-addressed fp is used downstream.
33. **`--dry` and dynamic deps.** When a `c.value()` dep is fresh or reusable, its artifact
    is used. Otherwise the request is reported `pending`: "needs X built first (dynamic
    dependency)". The graph still shows X as `missing -> build`.
34. **Reusing a stale entry uses `latest`.** If `latest` is missing or doesn't load, the
    artifact is rebuilt.
35. **Forced kinds are always rebuilt,** in place at the same fp, and the re-check under the
    lock is skipped. Their dependents' fps don't change, so dependents stay fresh.
36. **Result statuses** after a run are `fresh`, `built`, `reused`, `n/a`, `infeasible`,
    `failed` and `blocked`. `--dry` shows `status -> action` (for example
    `stale -> build`), and `pending` for unresolved dynamic deps.
37. **The executor starts one thread per job.** Jobs are dispatched in submission order, but
    a later job that fits starts before an earlier one that doesn't (backfill). The warning
    about clamping a demand to capacity is printed once per (resource, demand).
38. **`sh()` details.**
    - `env` is added to the inherited environment rather than replacing it.
    - Output goes to `crossflow.log` only; the terminal shows one line per build plus the
      log path when a job fails.
    - With `capture=True`, stdout is returned and also appended to the log.
    - Outside a job, `sh()` inherits the terminal.
    - `crossflow.log` is created for every build, even when `sh()` is never called.
39. **File hashes** are cached in memory for the life of the process, keyed by
    `(path, size, mtime_ns)`.
40. **Progress, warnings and the summary go to stderr.** Result tables and JSON go to stdout.

## Store (§6)

41. **The per-id `flock` is held for the whole build,** so builds of one id are serialized
    across processes. The second process then finds the entry complete and reuses it.
42. **`result.json`** for an artifact is `{"kind": ..., "fields": {...}}`. JSON files and
    `latest` are written atomically (temporary file, then rename).
43. **Infeasible results also update `latest`,** because they are completed builds.
44. **Path encoding.**
    - Relative paths are first made absolute against the current directory.
    - The encoding is then `out:` (under the out dir), else `root:` (under the project
      root), else `abs:`.
    - Decoding is driven by the field's type: `Path`, `list[Path]`, `dict[str, Path]`, each
      optionally `| None`.
45. **A stored result that fails to load counts as missing.** That covers a wrong kind,
    missing or unknown fields, a type mismatch and corrupt JSON. Its directory is removed
    before the rebuild.
46. **Each `meta.json`** also records `id`, `fp`, `start` (epoch) and `seconds`.
47. **`failed/` names** get a nanosecond suffix if two failures of one id land in the same
    second.
48. **`gc`** needs the store to itself (106). It removes whole id directories that have
    no kept entry, including their `.lock`, and prints the kept and removed counts.

## Flow, API, CLI (§8)

49. **Default `Flow.root`** is the directory of the module that creates the `Flow`. `load()`
    sets it explicitly.
50. **The schema is built and validated on first use.** `load()` forces this, which makes it
    "when the project loads". Registering config classes afterwards raises.
51. **`load()` side effects.**
    - It imports the file as module `crossflow`, replacing any earlier module of that name in
      `sys.modules`.
    - It puts the root on `sys.path`.
    - It changes the working directory to the root, so relative paths in the project (such as
      the spec's `Path("sw/bench").glob(...)` domain) work from any subdirectory.
    - The CLI restores the working directory afterwards.
52. **API sweep spec.**
    - `"*"` sweeps a domain.
    - A list sweeps a group key or a scalar field.
    - For list and dict fields, a list or dict is the literal value. This matches the CLI,
      where they are "never split".
    - Anything else is a single value.
53. **`flow.get`** takes one point. It raises `NotApplicable`, `Infeasible` or `FlowError`
    when there is no artifact. **`flow.plan`** returns every node, deps first.
54. **CLI parsing.**
    - `str` fields are scalar, so `key=a,b` sweeps them too. Use `key:="a,b"` for a literal
      comma.
    - `bool` accepts 1/0, true/false, yes/no and on/off.
    - For `X | None`, the text is parsed as `X`; use `key:=null` for None.
    - Assigning a key twice is an error.
55. **Swept keys** are keys given as `*` or with more than one value. The table shows only
    those columns.
56. **`--link` details.**
    - With no swept keys, the link is named after the kind (`results/icache_sweep`).
    - Existing symlinks are replaced.
    - Non-string values are written as JSON.
    - `DIR` and `-f PATH` are resolved against the directory `xflow` was started in, and
      printed paths are relative to it.
57. **`-f PATH`** is accepted before or after the subcommand.
58. **Exit codes:**
    - 0: success, including results that are n/a or infeasible
    - 1: a build failed or was blocked
    - 2: a usage, configuration or project error, raised before anything is built
59. **`xflow show`** accepts the same assignments as `get` and shows each point. It uses a dry
    plan, so nothing is built.
60. **`--dry`** prints the node graph table, then the result rows.

## Process and example

61. **Milestone order.** `examples/cpu_sweep` was committed with M5, because the M5
    end-to-end tests run on it. M6 added the acceptance tests through the real command line,
    the README and this file.
62. **The example's `crossflow.py`** is §10 verbatim except for two lines marked `EXAMPLE`:
    - stub tools from `./tools` are put first on `PATH`;
    - `Tools.vivado_bin` points at a stand-in `tools/Xilinx/...` instead of `/opt/Xilinx`.

    Because that stand-in path is absolute, `implement` ids in the example depend on where
    the checkout lives. That is acceptable for an example.
63. **The stub tools** append one line per call to `$STUB_LOG` when it is set. The tests use
    that to count builds.

## v0.3

The v0.3 work follows `PLAN-v0.3.md`. Where these decisions change an earlier one, the
earlier number is given.

64. **The plan's open decisions were taken as recommended:**
    - actions are in the core;
    - the line budget was raised;
    - `logged()` is the output fix, since notcl stays unchanged;
    - rules are named after their function.
65. **The line budget is ~2050, not the planned ~1970.** The core is 2035 lines. Actions took
    ~110 lines instead of ~75, and none of the trims available (shared helpers here and there)
    reached the budget without cutting error messages or readability.
66. **`load()` evicts the modules the previous `load()` imported,** except those from the
    Python installation (stdlib, site-packages). The plan said "every module under the
    project root", but that would also evict a `.venv` inside the project, or pytest's
    `conftest`. This rule also reloads helper packages outside the root, such as a project's
    `tools/`. (Supersedes 51.)
67. **Package projects.** In one directory, `crossflow.py` is checked before
    `crossflow/__init__.py`. Walking up, the nearest project wins. The project root is the
    directory containing the package. Submodules are imported with `pkgutil.walk_packages`,
    in its order; import errors propagate.
68. **Action names are the function's `__name__`,** not its qualname, because they are typed
    on the command line. Actions and rules have separate names. In `flow.kind()`, a kind wins
    over an action of the same name.
69. **An action that doesn't run exits with 1.** Unlike `xflow get`, where n/a is data, an
    n/a, infeasible or blocked action means the requested step didn't happen. An exception in
    `run` propagates (Python traceback, exit code 1). (Extends 58.)
70. **Actions take exactly one point,** and the error names the swept keys. `flow.do(dry=True)`
    returns a `Plan` with empty `.rows`. If anything was planned, the build summary is printed
    before `run` starts.
71. **Actions get no `uses=` or `version`:** nothing about them is stored. `Rule` objects
    are reused for them with `kind=None`.
72. **`uses=` hashing.**
    - Each object's source is parsed and dumped with `ast`. Modules count whole; functions
      and classes lose their decorators.
    - Comments and formatting don't count. A test of this edited a comment and correctly saw
      no change.
    - An object without readable source raises at registration, unless it is a function, in
      which case its bytecode is hashed.
    - `uses=` changes the fp only, never the id.
73. **Results-only stdout covers** `get`, `show` and the build phase of `do`. An action's
    `run` keeps the real stdout and terminal.
74. **The failure tail is the last 20 lines** of `crossflow.log`, read after the traceback is
    appended, so it usually ends with the exception.
75. **`logged()` uses `sh -c 'exec "$@" >>log 2>&1'`.** That's POSIX-only, like the store's
    `flock`. stdout and stderr both go to the log, and stdin is untouched.
76. **`describe()` details.**
    - Docstrings come from the class or function itself, not inherited.
    - Callable `Axis` domains are evaluated.
    - Variant values list the variant's own fields.
    - `xflow ls` groups rules and actions by module, in order of first registration.
77. **Ctrl+C during planning** (rather than building) can take until the planning threads
    finish before the process exits, because the pool joins its threads. Interrupts while
    building exit immediately.
78. **notcl is a test-only dependency** (`pip install -e .[test]`). The notcl tests skip when
    notcl or `tclsh` is missing.
79. **CLI output is for reading: tables, styles, and long values in brief.**
    - **Tables:** listings (`ls`, `get`, `--dry`, `show`) are tables whose columns line up,
      across modules too, which become heading rows. On a terminal too narrow, the last
      column is cut first, since it is usually free text such as docs or paths, then the
      widest others, down to their header. Output that isn't to a terminal is never cut:
      scripts get it whole.
    - **Styles:** only on a terminal, with `NO_COLOR` and `FORCE_COLOR` honoured, so pipes,
      files and captured output stay plain text. Every table cell has one of three roles,
      used the same way everywhere, so the eye learns where to look:
      - **label** (bold): what the row is about, such as the rule, param, variant, kind or
        file;
      - **value** (cyan): its main value(s), such as what a rule makes, a default, a field
        or read, a variant's settings;
      - **dim:** the rest, such as types, ids, hashes, resources, docs and table headers.
    - **Statuses** keep the tone of each word, so "stale -> build" is yellow, then blue.
    - **Headers:** section headers, and the group and module sub-headings within them, never
      use the value colour. `XFLOW_HEADERS` picks their style: `magenta` (the default),
      `underline`, `bar` (reversed) or `caps` (bold, upper case, in the terminal's own text
      colour). All four read on dark and light terminals; bright white, for one, would vanish
      on a light one.
    - **Brief values:** long values are summarised (`[1534 entries: rtl/a.sv, …]`), and `show`
      counts input files beyond 12 instead of listing them. It names what it shortened and
      the command for one in full: `--part fields.files`. `-v` restores everything.
    - **Why `--part`:** querying one value is an option of `show`, not a new command, since
      `show` already resolves the artifact from a kind and a point. Lists print one entry per
      line, so `--part fields.files | xargs …` works.
    - **Files:** a file's hash comes before its name, so the fixed-width column lines up.
    - **Where:** the presentation helpers are in `term.py` (about 120 lines). The CLI grows by
      about 100 lines.
80. **An invocation globs and hashes each source tree once.** A project with 11,800 stored
    entries took 100 s to plan. Its rules globbed the same trees for every node: about
    100,000 globs and 1.5 million `isfile` calls per plan. A synthetic copy (10,830 nodes,
    globs of about 1,500 files) planned in what would be 34 minutes.
    - The engine caches each glob, and each union of globs, already sorted. Sorting uses a key
      equal to pathlib's order, without its slow comparisons.
    - Each distinct file set's hashes and canonical JSON are computed once. Its JSON is spliced
      into the fp's bytes, so fps are unchanged (checked against the previous engine; a test
      checks the fp still equals `H(...)`). File sets are keyed by the node's globs, which
      determine its files within an invocation.
    - The synthetic plan now takes 9 s.
    - SPEC 5.2 already allowed caching file hashes per invocation. Globs are cached the same
      way: an invocation sees its sources as they were when it first read them.
    - This was first made for the web UI, which plans every stored artifact (web UI branch).
81. **A rule that calls `sys.exit()` fails, rather than hanging the request.** Its
    `SystemExit` was lost in a future's done-callback, so the node never finished and
    `xflow get` waited forever. The run now catches it like any other error: the log tail is
    shown and the entry moved to `failed/`. The callback also turns any exception into a
    failure.
82. **`xflow ls --stored` lists the store, by kind, with fresh or stale.**
    - **Why `ls`:** it is an option of `ls`, which lists what a project has; `--stored` lists
      what it has built.
    - **Fresh or stale:** reading `meta.json` tells which entries exist, not whether they are
      fresh. That takes a dry plan of their points, as the web UI does: 11 s for 10,830
      entries with 80.
    - **Orphans:** an entry the flow no longer produces at its point (an unknown kind or key,
      or a different id now) shows as `orphan`, with the reason. `gc` keeps those entries,
      since `latest` still reaches them; this shows which ones they are.
    - **Columns:** one table per kind, whose columns are the keys set in any of its points
      (`–` for a default), then status, build time and id. Rows sort by point, numbers as
      numbers.
83. **`show --explorer` opens the store folder,** because that's where a build's reports, logs
    and outputs live, and its path is two hashes long.
    - **Which entry:** the fresh entry, else the latest built, so a stale artifact still shows
      its last results; it says which.
    - **Opener:** each platform's own: `open` on macOS, `os.startfile` on Windows, and on
      Linux `xdg-open`, `gio open` or `wslview`. It starts detached and isn't waited for.
    - **Over SSH:** with no display, it is an error that gives the path, not a silent no-op.
    - **Sweeps:** at most 5 windows. A sweep beyond that is an error, since a hundred windows
      is never what you meant.
84. **The store's folder is `build/` (0.4), no longer `.crossflow/`.** It's where users look
    for build outputs, and what other flows call it (pydesignflow uses `build/` too).
    - **Not hidden:** Python's glob skips hidden folders, so a `**` glob from the root never
      reached `.crossflow/`. It would reach `build/`, take a rule's outputs for its inputs and
      make every build stale the next. So `c.files()` drops matches inside the store, whatever
      its location. The walk into it remains, a cost only for globs from the project root.
    - **No automatic move:** moving a store can't be undone in a shared setup, and `build/`
      may already be another tool's. Until 1.2.1, pycrossflow warned, once per project and
      process, while `.crossflow/store` existed and `build/store` didn't, and said how to move
      it or keep it with `CROSSFLOW_STORE`. Fingerprints don't involve the folder, so a moved
      store stays fresh.
    - **Minor version (0.4):** the change needs users to act.
85. **A code-only change makes a build *outdated*, which is reused (0.5).** Rules get
    tweaked: a report added, a log line, a refactor. Rebuilding a synthesis run for that is
    the wrong default, and `sticky` only helped rules marked in advance.
    - **Detection:** the latest entry's `meta.json` has the same input file hashes and dep
      fps as the current point, and only the code hash differs. Nothing is added to the fp
      formula; a build made before 0.5 is judged the same way.
    - **Reused like a fresh one,** for every rule, sticky or not, whatever `--stale` says:
      its fp is the old one, so dependents stay fresh and nothing cascades. Rebuilding it
      changes its fp, and dependents then see a changed input.
    - **One warning per command,** naming the outdated builds reused and the two ways out:
      `--rebuild`, or `version=` for changes that make old results wrong. A warning per
      build would drown a sweep.
    - **`version=` is the hard invalidation:** it changes the id, so old entries aren't even
      candidates. That was already its job (20); now it's the only automatic one for code.
    - **Docstrings no longer count as code** (19 is amended): editing documentation shouldn't
      even make a build outdated. Leading docstrings of modules, classes and functions are
      dropped from the AST before hashing. Rules with docstrings show as outdated once after
      upgrading.
    - **`--rebuild` replaces `--force`.** A bare `--rebuild` renews everything that isn't
      fresh (outdated, stale, sticky included); `--rebuild K1,K2` rebuilds those kinds even
      when fresh, which is what `--force` did. `--force` stayed as a hidden alias until 1.2.1. A value
      with `=` is an assignment, so `get cycles --rebuild sw.bench=x` does what it reads as.
      Python takes `force=` and `renew=True`.
    - **Minor version (0.5):** builds that used to be rebuilt are now reused.
86. **A field added to a kind is absent from older builds; reading it fails loudly.**
    Requiring a default for every new field would make the common case (a rule now reports
    something more) a chore, and a made-up default is a silent wrong answer.
    - **Loading:** a stored result keeps the fields it has whose types still match. Other
      declared fields take the class default if there is one, and are absent otherwise.
      Fields the class no longer declares are ignored. A stored result of another kind still
      counts as missing (it can't be the same artifact).
    - **Reading an absent field** raises `MissingField`, a `FlowError` and an
      `AttributeError`. So `getattr(a, "f", None)` and `hasattr` work for optional reads.
      Its message names the build, its date and the command to rebuild it.
    - **When it fails a build,** the failure lists the outdated deps lacking fields with a
      `--rebuild KIND` command each, and the bare `--rebuild` for the whole point. The
      exception's own rebuild sentence is dropped there, so it isn't said twice.
    - **Caveat:** a dependent edited to read the new field is itself outdated, so it's reused
      and nothing fails until it actually runs (a new point, a changed input, `--rebuild`).
      That's consistent: its stored result was made without the field, and is still valid
      for what it read then.
    - `show` lists absent fields as not in this build.
87. **The public API type-checks (0.5.1).** Pylance flagged every `class Fpga(Target,
    abstract=True)`: `@flow.config` was annotated `type -> type`, so a decorated root was a
    plain `type` to checkers, and its variants' class keywords hit `type.__init_subclass__`.
    - `config` returns what it's given (a `TypeVar` bound to `type`).
    - **`Axis()` is a function typed as its default,** like `dataclasses.field`, returning an
      internal `_Axis`. A class with a checker-only `__new__` worked for pyright but not mypy.
      The cost: `isinstance(x, Axis)` no longer works, which only internals did.
    - `sh()` has overloads, so `capture=True` gives `str`, not `str | None`.
    - **`py.typed`** is shipped. Without it mypy treats the package as untyped and rejects the
      class keywords of any subclass of its classes.
    - **A test runs pyright and mypy** on a sample and the example project, and checks that a
      wrongly typed `Axis` default is reported. It skips when they aren't installed (pyright
      fetches Node on first run), so the core's test deps stay pytest only.
    - Only the API is in scope: mypy on the package's own source still reports internals
      (dynamic `_xf_*` attributes and the like).

## Helpers that projects kept writing (0.6)

Boilerplate that projects on pycrossflow wrote for themselves, sometimes identically.

88. **`Group.variant(..., default=True)`.** Projects turn a registry (programs, boards,
    testbenches) into variants and wrote their own copy of `variant()` only to mark the first
    one the default. The keyword is keyword-only, like `base`, so a field called `default`
    (or `name`, `base`) can't be set through `variant()`; class syntax still can. `-` in a
    variant name also splits the CamelCase class name (`rv32ui-add` → `Rv32uiAdd`).
89. **What Python code prints in a job goes to its log.** Projects wrote a `note()` that wrote to
    `job_log()` or printed, and code that forgot it (a pin check's report) printed between
    other jobs' progress. The first build in a process wraps `sys.stdout` and `sys.stderr`.
    The wrapper writes to the log of the job on the current context, opening it per write,
    and passes through everywhere else; it stays installed. `say()` writes past it, so
    pycrossflow's own messages (a failure's tail included) stay on the terminal. Not covered:
    threads that a run starts, which don't inherit the context; `logging` handlers holding
    the old stream; `sys.stdout.buffer`.
90. **`c.file(path)`.** Projects wrote a `one_file()` helper, or `c.files(x)[0]`, which picks the
    first of several or fails with an `IndexError`. A path that matches nothing, or several
    files, is a `FlowError` during plan, naming up to three matches.
91. **`tool_version(*cmd)`, in `helpers.py`.** Projects probe their tools (`vsim -version`)
    rather than pin version strings (§9.6), each with a cached "first line it prints" helper.
    It lives outside the core modules, which don't use it. The exit code is ignored, since
    some tools print their version and exit nonzero. It is cached per process, because a
    sweep reads it at every point, and `load()` clears the cache, so a long-running process
    sees an upgrade once it reloads the project.
92. **A build whose inputs changed while it ran is kept, in place, but never fresh (§5.5).** A
    synthesis rule typically reads the RTL for minutes through a sources rule's file list; an
    edit meanwhile stored a netlist of unknown content under the fp of the old one, which
    counts as fresh again once the edit is reverted (or the branch switched back). Copying
    the sources into the store first narrows the window but doesn't close it.
    - The check covers the files of the node's fp, its deps' included: the files a tool reads
      usually come through a dep (the sources rule), not the long rule's own globs. Filesets
      shared by nodes with the same globs are checked once.
    - Moving the entry to a different fp was tried and dropped: out dirs are never renamed
      (§6), because EDA tools embed absolute paths in what they write.
    - Failing the build was the simplest option, but it throws away a long synthesis because
      a file was saved, where sticky reuse would have kept going.
    - So the entry stays at its fp with an `inputs-changed` marker (written before
      `result.json`). Freshness needs the fp and no marker; `_why_not_fresh` never calls a
      marked latest entry outdated.
    - Dependents' fps use a key unique to that build (`changed_key`) in place of its fp.
      Otherwise a later clean build at the same fp (in place) would leave what was built on
      the changed one fresh. A sticky reuse reads the key back from `meta.json`, so its
      dependents stay fresh across runs. Builds later in the same run whose fp covers the
      file are marked too: they may have read the new version.
93. **`Flow.root` is the project root while the project imports.** It was the folder of the
    module that made the `Flow`, i.e. `crossflow/` for a package, until `load()` set it, so
    projects computed their own root. Now it's the folder the caller's top-level package is
    in (from `__package__`), or the caller's folder for a plain module.

## Sharing resources between processes (0.7)

94. **`Flow(hold=)` is a hook around each run, not a machine-wide pool in the core.** A
    project ran several `xflow` commands at once, one per git worktree, each counting its
    `resources` as if it owned the machine. It added a pool of `flock`ed slot files. Without
    a hook, it replaced `flow.rule` with a version that swapped each `Rule.fn` for a wrapper
    after registration. That depended on the code hash being taken in `Rule.__init__`, and
    it missed actions.
    - The pool itself stays out of the core. Its scope is the machine (other projects, scripts
      that don't use pycrossflow). Its directory and capacities are machine settings. Its
      useful extras, such as waiting for free memory or counting what cgroup-capped jobs may
      still grow into, are Linux policy.
    - The executor's interface (§7) was the other candidate. A backend replaces scheduling,
      while the hook only adds admission, which composes with the local capacities.
95. **Where a build enters it:** under the store lock, after the check for an entry another
    process just finished, and before the out dir is prepared and `build` is printed. A build
    waiting for a slot holds only its thread and its local capacities. A build someone else
    finished takes no slot. The wait isn't counted as build time, and `build` means it
    started. A `contextlib.ExitStack` in the existing `with` keeps `_build`'s shape.
96. **The hook gets the declared demand,** not the clamped one: `-j 2` doesn't make an 8-thread
    tool use fewer cores. It gets a copy, so it can't change the rule's resources. Its
    `label` is what the `build` line prints, so a pool's status can say which build holds
    what. A richer argument (the node) was left out: `(demand, label)` takes plain values,
    and an existing `hold(demand, label)` context manager fits without an adapter.
97. **An empty demand skips the hook.** `resources={}` (an aggregation, an action that
    declares nothing) runs as before. A hook that reads "no demand" as "one cpu" then doesn't
    put a slot on every GUI action.
98. **Actions take `resources=`,** default `{}`, checked against `Flow(resources=...)` like
    a rule's. The executor still doesn't schedule actions: they run in the calling thread
    after their deps, when nothing else in the invocation is running. So their demand reaches
    only the hook and `xflow ls`, for example a board that several processes share.
    `Engine.action` returns `run` wrapped, so `xflow do`, `flow.do()` and any other caller
    get the hold.
99. **A hook that raises fails the build** with `hold raised ...`, printed like a run's
    failure, and blocks its dependents. Nothing was prepared, so nothing goes to `failed/`.
    If its exit raises after a successful run, the job reports a failure, but the entry was
    committed, so the next run uses it.

## License and 1.0

100. **MIT license, and 1.0.** pycrossflow is a library that projects import, so a copyleft
    license would raise the question of whether a `crossflow.py` is a derived work; MIT
    doesn't, and matches what the web UI bundles (Preact, dagre: MIT). Apache-2.0 was the
    alternative, for its patent grant.
    - **The package says so:** `license = "MIT"` (an SPDX expression, PEP 639, which needs
      setuptools 77) and `license-files`, so wheels carry `LICENSE` and `License-Expression`.
    - **Nothing to pass on from the core:** it uses the standard library only. Test and build
      tools (pytest, notcl, pyright, mypy, TypeScript, Vite) aren't distributed.
    - **Semantic versioning from 1.0:** a change that needs users to act bumps the major
      version; until 1.0 the minor version did that (84, 85).

## Several machines

101. **Ids don't depend on where things are installed.** The example and §9.6 recommended a
    derived value holding a tool's absolute path. A rule that reads it has that path in its
    id, so two machines, or two checkouts, with the same sources disagree about what the
    artifact is. The derived value is now relative to the install root, and the root is a
    module constant.
    - **Why not `c.peek()` for the path:** the rule must then also read the version, and
      nothing notices if it doesn't. A relative path contains the version, so the one read
      covers both.
    - **Existing projects** keep working. A rule changed this way gets a new id once, which
      costs a long step one rebuild. It's worth it once its results are to be used on another
      machine or in another checkout.
    - A test plans every kind of the example at two different paths and compares ids and fps.

102. **The code hash doesn't depend on the Python version.** It hashed `ast.dump()`, which
    leaves out empty lists from Python 3.13 on, so 3.12 and 3.13 disagreed about every rule.
    Two machines, or a shared store used by both, then rebuilt each other's results.
    pycrossflow now writes the tree out itself, exactly as 3.13 does.
    - **3.13's form rather than a new one,** so nothing changes for those on it. On 3.11 and
      3.12, existing builds become outdated: reused, with a warning, until renewed.
    - **3.12 also parses differently:** it ends the format of `f"{x:>{n}}"` with an empty
      string. Empty strings inside f-strings are left out.
    - Checked on 1,270 source files with 3.11, 3.12, 3.13 and 3.14: equal everywhere, and on
      3.13 equal to `ast.dump()`. A test pins the hash of a function with the odd cases.
    - Objects without source (`uses=` of something compiled) still hash their bytecode, which
      differs between versions.
103. **Only what is needed is built.** A missing dep used to be built before anything looked at
    what was made from it, so a machine lacking one small tool reported a finished result as
    blocked, and a reused sticky build still rebuilt its inputs. Now everything is decided
    first and building goes top-down (§5.3).
    - **Paths into other entries:** a fresh artifact can hold a path to a dep's file. If that
      entry is gone, the dep is needed after all, or the caller gets a dead path. `Path`
      fields and strings are searched for paths into the store. The contents of files are
      not: a file list naming a dep's generated file fails the tool that reads it, and
      `--rebuild` of the file list's kind repairs it. This takes a deleted entry to happen;
      `gc` keeps the deps of what it keeps.
    - **Not "all deps all the way down" for a build:** that would cover file lists, but a small
      report over finished bitstreams would then rebuild every missing netlist below them.
    - **Failures:** a failed dep blocks only what waited for it. Whether it blocked an up to
      date artifact would otherwise depend on which came first.
    - **`--rebuild` still reaches everything below a request,** needed or not, and what depends
      on it waits for it. A dep that is merely missing isn't rebuilt by a bare `--rebuild`.
    - **The warning about reusing a stale sticky dep stays,** even when nothing runs: it is the
      only sign that a fresh artifact rests on an old one.
    - Compared with 1.0.0 on 4,000 runs over random graphs, edits, deletions, failures and
      options: the same results, except where 1.0.0 was blocked by a dep nobody needed; 17%
      fewer builds; nothing built twice.
104. **Paths relative to the store.** An entry is at the same place within every store, since
    ids and fps don't depend on the machine. A path from one entry to another is therefore
    valid everywhere, if it is written relative.
    - **`Path` fields into another entry** are stored as `store:<id>/<fp>/...`. They were
      `root:build/store/...`, right only for the default store, and absolute for any other.
      Old entries are still read.
    - **`rel()` leaves paths outside the project and the store alone.** `../../../../../opt/x` would
      be no better than `/opt/x`, and a file list mixes sources with PDK files.
    - **`rel()` refuses relative paths** rather than guess what they are relative to.
    - **`$XFLOW_STORE` is the directory of the entries,** not `$CROSSFLOW_STORE` (one level up):
      that is what paths are written against.
    - **Not rewritten automatically:** pycrossflow can't know which strings in a tool's output
      are paths, and changing files after the tool is done could break them.
105. **`xflow check` is a command.** It works on what is stored, so a long build made earlier can be
    checked without running it again. It looks where a dependent would: at the fields and the
    files they point to. Logs and reports nobody reads are full of harmless paths.
    - **The home directory counts too,** as tools and PDKs often live there. `/nix/store` doesn't:
      its paths name their contents.
    - **Symlinks** with an absolute target are findings; what they link to isn't followed.
    - It reads about 1.5 GB/s.
    - Tried with Verilator 5.054: a simulator built from a `rel()` file list has no findings and
      runs after the project is moved. Built from absolute paths, six of its files name them,
      the binary included.

## Fixes in 1.2.1

106. **`gc` is refused while the store is in use.** It took each id's lock in turn, so it waited for
    a running build and then deleted the result, which wasn't there when it had marked what to
    keep. It also deleted entries a running build or action was still reading (fresh, but not the
    `latest`, after sources were changed back), and the work folder of a running action.
    - **One lock for the store:** runs and actions hold it together, from choosing entries until
      they are done, and gc needs it alone. The locks per id only cover the entries being
      built, not those being read.
    - **Refused rather than waiting:** a build can take hours, and so can an action that keeps a
      GUI open.
    - **Dry runs don't take it.** They write nothing, and read each entry at once.
    - A store that can't be written isn't locked, so finished results can still be used from it.
107. **A file outside the project counts under the path it was asked for by.** All files were hashed
    under their path relative to the project, so `/opt/pdk/x.lib` became `../../opt/pdk/x.lib`, and
    the fp depended on where the project was.
    - **Absolute pattern, absolute path; relative pattern, relative path.** `../ip/*.sv` means a
      folder next to the project, wherever both are, so it stays as it was.
    - **Files in the project stay relative,** also when an absolute pattern finds them. The pattern
      itself is part of the id, so such ids still differ between checkouts. Rewriting it would
      change ids, and with them lose the sticky builds stored under them.
    - The price is that builds using such files become stale once.
108. **Leftovers from before 1.0 are gone:** the hidden `--force`, the warning about `.crossflow/`, and
    opening folders on Windows, where the store can't work (it needs `fcntl`).

## Sharing heavy results (1.3)

109. **A result that is used becomes the `latest`.** `gc` keeps what `latest` reaches, which was the
    build made last. After a change was undone, that wasn't what the sources make, so `gc` deleted
    the fresh result and kept the other. Outdated and stale builds that are reused are the latest
    already. Dry runs write nothing, and a store that can't be written still works.
110. **Other machines are named on the command line only,** never in the project. The project and its
    flow code are the same everywhere, so they can't say who is in charge; and who uses which
    machine differs between people.
111. **One tag, `heavy`.** Asking other machines costs a connection, and copying costs time, which
    doesn't pay for what is built in seconds. The project knows which rules take hours. Without
    `--workers` or `--on` the tag does nothing, and it isn't part of any hash.
112. **Only exact results are fetched.** Hashes say whether a result fits; nobody has to know which
    checkout is newer, and git isn't involved. Outdated or stale results of other machines would
    need a policy of their own.
    - **An exact result elsewhere beats an old one here,** as it is what a rebuild would give.
    - **A build that goes on elsewhere is waited for:** it started earlier, so it is done earlier.
113. **`--on` compares fps before it builds.** The other machine plans the same points and tells what
    each artifact would be made of. This finds everything a rebuild would be based on, in a
    fraction of a second, and can name the difference. Comparing the whole projects would refuse
    over files that don't matter.
    - **Sources aren't sent.** Two people's changes on a worker would overwrite each other. How the
      checkouts are kept the same is up to the user.
    - **Reused builds are pinned.** An fp depends on which build of a sticky dep was chosen, so
      that is decided once, here, and the worker is told.
114. **No server.** Workers run a command per request (`python -m pycrossflow.share.agent`), and only
    the runs asked for stay, each in a session of its own. There is nothing to install, start or
    update besides the project's venv. Fetching needs only `sh`, `tar` and `flock`.
    - A run is named after what it is to build, so the same command finds it again.
    - Whether a run goes on is told by a lock it holds, which the kernel drops when it dies.
115. **What a result names comes along.** On one machine, a file list may point into another entry,
    which is there. So a copy brings the entries that its fields and files name.
116. **Absolute paths of the other machine are a warning.** Most do no harm (debug info, a comment), and
    refusing would throw away hours of work.
117. **All of this is in `pycrossflow/share/`, `xflow check` included.** The core asks a `source` for a
    result in two places (before building, and before reusing an old one) and can be told which old
    builds to use (`pins`).
    - **The size limit is a test:** 2,300 lines without the command line and `share/`. The spec said
      ~2,050 while the core had grown to 2,250. A number nobody checks isn't a limit.

## Web UI (webui branch)

- W1. **The web UI is optional and outside the core.**
    - The server (`pycrossflow/web.py`) is imported only by `xflow web`. The core changed by
      two small hooks: `cli.parser()` (so the UI parses commands exactly like the CLI) and
      `Engine.action_deps`.
    - The core is therefore ~2053 lines without `web.py`, against the ~2050 target.
    - `web.py` uses the standard library only.
- W2. **The built page is committed** into `pycrossflow/webui/` and shipped as package data, so
    users need neither npm nor Node. `tests/test_web.py` checks that the build is complete.
- W3. **Stack: Vite + Preact + TypeScript, and dagre for the layout.** The graph is hand-drawn
    SVG, without a graph library: the page is about 96 KB of JavaScript, 33 KB gzipped. System
    fonts only, because a local tool shouldn't depend on font CDNs.
- W4. **What the graph shows.**
    - Every stored artifact, re-planned dry at its recorded point. Planning decides fresh or
      stale; if the flow no longer produces that id at that point, the artifact is an
      *orphan*.
    - Plus the points of watched requests: any `get` or `do` the UI planned or built. They
      persist in `<store>/web.json` and are removed from the left pane.
    - The whole parameter space is never enumerated.
- W5. **One command path.** The composer, the command line and every button send an `xflow`
    command line to `/api/command`; the server parses it with `cli.parser()`. `get --dry`
    and `do --dry` add a watched request, and `get` also watches its request.
- W6. **Jobs run in the server process.** Builds use a normal `Engine`, in a thread per job;
    concurrent jobs share the store's locks like separate processes do.
    - Live states come from the job's engine: `queued` until the out dir has a
      `crossflow.log`, then `running`, then `built`.
    - Failed and blocked marks stay until "Clear finished".
    - Actions run in a job thread too (not the main thread), with
      `<store>/work/<action>/action.log` as their job log, so `logged()` and `sh()` write
      there. GUI tools still open on the server's display.
- W7. **`show`, `ls` and `gc` capture the CLI's own text output** and show it as a finished job,
     under a lock, because `redirect_stdout` is process-wide.
- W8. **Polling, not push.** The page polls `/api/state` every 1.2 s while a job runs, every
     10 s otherwise, and on refocus. Logs are tailed by byte offset. Each poll re-plans the
     stored artifacts; a full matrix of about 200 nodes plans in well under a second.
- W9. **Localhost by default.** The API can run any rule of the project. `--host` on another
     address prints a warning, and there is no authentication.
- W10. **`/api/reload` re-imports the project** (after editing it) and is refused while jobs run.
- W11. **Point labels show only the keys that tell nodes of a kind apart**, by their last segment
     (`bench=median`).
- W12. **Layout and initial view.**
     - The layout is left to right; a button switches to top-down.
     - A graph too big to read when fitted starts at 85% scale, top left, and you pan from
       there (on phones in particular).
- W13. **The demo build** (`npm run build:demo`) answers from `demo/demo.json`, written by
    `webui/scripts/snapshot.py`, and refuses commands. It exists so the UI can be looked at
    without a server, for example on a phone. Paths under the project root are rewritten to
    `~/<project>`.
- W14. **Filtering by variant and param uses what an artifact depends on, not its point.**
    - A point holds only what was asked for, so a default (`cpu` unset) or a dep's config
      would be invisible to a point filter.
    - `uses` takes each node's reads, adds the variant of every group whose fields it read and
      of every `when` its rule matched, and unions them over its deps. An elf compiled for a
      bench doesn't depend on the CPU; its cycle count does.
- W15. **Keys an artifact doesn't use pass a filter by default.** `cpu=picorv32` keeps the shared
    software build in view, so the lineage of the filtered results stays whole. A checkbox
    makes the filter strict.
- W16. **The filter lists only keys that tell artifacts apart.** Keys with one value, and group
    fields that only mirror the variant (`cpu.xlen` when every variant has one value), hide
    behind "Show all N keys".
    - Point labels read from `uses` too. Per kind, keys are picked greedily by how many pairs of
      nodes they tell apart, counting only pairs that both use the key: an `iss` node lacking
      `cpu.icache` isn't thereby told apart from a Verilator one, so it gets `exec=iss`.
    - Each node then keeps only the keys it needs, fields dropped before variants, in the order
      picked, so the most telling value comes first and survives truncation:
      `bench=median icache=4096` next to `bench=median cpu=picorv32`.
- W17. **On a phone the filters live in a sheet** opened from the Graph tab's Filter button, with
    a live count, rather than on the Browse tab, so filtering doesn't hide the graph.
- W18. **Big graphs: measured, then fixed where the time went.** `scripts/synth.py` writes
    synthetic snapshots and `npm run perf` times the interactions, with a frame-gap budget.
    - Before: 1000 nodes took minutes to lay out (dagre, with wide fan-in), and every pan
      frame, hover and selection re-rendered every node.
    - After: 10,000 load in about 0.4 s. Pan, zoom, hover and select stay at one frame;
      filters take 0.1–0.15 s.
- W19. **dagre up to 600 nodes plus edges, a layered layout of our own above.** dagre looks best
    for the usual graph (crossing reduction, edges routed around nodes), so small graphs look
    as before.
    - The layered layout: ranks by longest path, each node then pulled towards its users;
      barycenter ordering; positions per rank by isotonic regression towards the neighbours'
      mean. It runs in about 0.1 s at 10,000 nodes.
    - It doesn't route long edges around nodes. At that size the picture is about structure,
      not single edges.
- W20. **The view is not state.** Panning writes the layer's transform attribute directly. A
    re-render is scheduled once per frame, and only when something drawn from the view must
    follow (the popover, or the drawn window). The node and edge layer is a component that
    re-renders only when its inputs change.
- W21. **Draw the window, and draw zoomed out differently.**
    - Over 300 nodes, only the viewport and 30% around it is drawn.
    - Below zoom 0.45, nodes and edges become one SVG path per look. Thousands of elements
      would make every pan frame slow, and text is unreadable at that size anyway. Clicks hit
      the layout's boxes; there is no hover popover when zoomed out.
    - Under 300 nodes, everything is drawn, so the DOM stays complete for small graphs.
- W22. **Labels: the same rules, counted instead of enumerated.** Node pairs a key list doesn't
    tell apart are counted per pair of key signatures, from integer class numbers per key list,
    rather than by visiting every pair. The results are the same as before (checked against the
    old version), at about 15 ms instead of 300 ms for 1000 nodes.
    - Labels are cached per kind by node ids, since an id fixes the point and config.
- W23. **(Replaced by W28.) The server reuses its plan rather than re-planning on every poll.** Planning 2800 stored
    artifacts takes 1.2 s, as long as the poll interval while a job runs. Rules for reuse:
    - while a job runs, the plan made when it started is reused, and the job's engine gives
      the statuses that change;
    - while idle, a plan is reused for up to 30 s;
    - a refresh or coming back to the page asks for a fresh plan.
    The client also drops a poll whose response is unchanged before parsing it.
    - The engine's planning thread pool was left alone. For dry runs one thread is twice as fast
      on small rules, but planning can be I/O-bound (globbing and hashing large trees), where the
      pool helps.
- W24. **Paths open in a new tab, served only from the project and its store.**
    - The server marks which field values are paths, since JSON turns a `Path` into a string.
    - `/api/file` refuses anything outside the project root and the store (`..` normalized;
      symbolic links inside are followed, being the project's own). An artifact pointing at,
      say, a tool under `/opt` isn't opened.
    - Text goes out as `text/plain`, whatever its extension, so `.sv` or `.log` files show
      instead of downloading.
    - HTML, SVG and XML get `Content-Security-Policy: sandbox`. They render, but can't run
      scripts against the UI's API, which can start builds. PDFs and images aren't sandboxed,
      since Chrome won't show a sandboxed PDF.
- W25. **A node and its popover hover as one.** Leaving the node starts a 300 ms grace period; the
    pointer reaching the popover cancels it. So the popover's links can be clicked and a long
    one scrolled, and moving to another node switches at once. Popovers also stay below the
    toolbar.
- W26. **Idle means idle.** Measured, an open page with no job running draws no frames and uses
    about 0.1% of a core; so does the server. While a job ran, though, the page redrew 60 frames
    a second: the running nodes' pulse was a smooth opacity animation, and SVG elements can't be
    animated by the compositor, so each frame repainted the graph. On a big graph, or a browser
    that paints SVG on the CPU, that is most of a core, for as long as the job runs (a long build,
    or an action keeping a GUI tool open). Fixes:
    - the pulse blinks in two steps: 2 repaints a second instead of 60 (5 running nodes on
      screen: 9% of a core before, 2.5% after, here); a test keeps it stepped;
    - polls (state every 1.2 s while busy, a followed log every 1 s) pause while the tab is
      hidden, and coming back refreshes;
    - a rule that calls `sys.exit()` hung its request, leaving the job (and so the pulse and
      the fast polling) running forever; fixed in the core, as 81.
- W27. **An invocation globs and hashes each source tree once:** made for this web UI work and
    moved to the core, as 80.
- W28. **The server never plans on a request.** This replaces W23.
    - **Why:** state() planned under the lock that commands take too, so with a 100 s plan,
      the Run button waited 100 s. The page stayed empty until the first plan, and an idle page
      re-planned every 30 s, which with plans that long meant planning without pause.
    - **Background planner:** a thread makes plans outside the lock, and state() answers at
      once from the last one.
    - **Before the first plan:** the store alone is shown, every artifact `checking`.
    - **When it re-plans:**
      - requests are planned on the last plan's engine, which has memoized every node, so
        adding one costs only its new nodes;
      - after a job finishes, its built nodes show as built until the next plan has them;
      - otherwise only when something changed: store entries (each `latest` file's mtime), the
        last plan's input files, or the directories holding them. Checking that by `stat` takes
        a fraction of a second for 10,000 entries, done at most every 10 s (or 20 times the
        last check's time) while a page polls.
    - **Store reads:** stored `meta.json` files are cached by their `latest` mtime, slimmed to
      what the UI needs. They list every input file's hash and can run to 100 KB each.
    - **Responses:** the state is gzipped (3.1 MB to 0.38 MB for 10,830 nodes) and carries an
      ETag, so an unchanged poll is an empty 304.
    - **Result:** on the synthetic project, the first answer is instant, the store shows after
      4 s and the statuses after 12–20 s. A command answers in 10 ms, even mid-plan. An idle
      server uses under 1% of a core.
- W29. **Shift-click hides.** Each filter chip, and each status pill in the header, has three
    states.
    - A click shows only what it matches, as before; a shift-click hides it.
    - A plain click on a hidden chip shows it again rather than switching it to "only", so
      undoing is one click.
    - Hiding a variant or param value hides every artifact that uses it, so an aggregate that
      used it alongside others goes too, the mirror of what a click shows.
    - Phones have no shift key: right-click (long-press on Android) also hides. iOS Safari
      doesn't fire that, so there the filter is show-only.
    - Hidden chips are struck through with a dashed border, and count in the Filter button.
- W30. **Job results are data, linked to the rest of the page.**
    - **Why:** the jobs pane showed the CLI's text table, which the page couldn't connect to
      anything.
    - **Server:** a finished job carries rows, from the same (point, node, result) triples
      the CLI formats. The CLI's text stays, folded under "Text output". Field lists are cut to
      8 entries, since a file list can hold thousands.
    - **Hover:** hovering a row (or a job) lights its node(s) up in the graph with a halo, and
      its point's values among the filter chips.
    - **Click:** clicking a row selects the node and centers the graph on it. The glide lasts
      320 ms, none with reduced motion, and there's no move if the node is already in view.
    - **On finish:** a finishing `get` or `show` does the same for all its rows, with a 2.5 s
      highlight. A notice says when the filters hide some of them.
    - **Show:** `show` now runs as a job like `get`. It plans, which can take a while, and
      captured stdout no longer shares the state lock.
    - **Phones:** the popover of a selected node goes below it (or above), not over it, since
      centering puts the node where a side popover would cover it.
- W31. **What an action prints goes to its `action.log`,** as a job's output goes to its
     `crossflow.log` (89): `_run_do` calls `route_output()` before it sets the log for the
     action, so `print()` in its run lands there alongside `sh()` and `logged()` output.
- W32. **The page ships its dependencies' notices.** The bundle contains minified Preact and
    dagre, and MIT asks that their copyright and permission notices go with every copy.
    - **Vite writes them** (`build.license`) to `THIRD_PARTY_LICENSES.md` beside the page,
      from what it actually bundled, so the list follows the dependencies. The package data
      includes it and a test checks it's there.
    - **graphlib isn't listed separately:** dagre's build inlines it, so Vite sees only dagre.
      Its notice is dagre's, word for word (same author, same years), so dagre's entry covers it.
    - The build tools (TypeScript, Vite) aren't distributed and need no notice.

102. **The code hash doesn't depend on the Python version.** It hashed `ast.dump()`, which
    leaves out empty lists from Python 3.13 on, so 3.12 and 3.13 disagreed about every rule.
    Two machines, or a shared store used by both, then rebuilt each other's results.
    pycrossflow now writes the tree out itself, exactly as 3.13 does.
    - **3.13's form rather than a new one,** so nothing changes for those on it. On 3.11 and
      3.12, existing builds become outdated: reused, with a warning, until renewed.
    - **3.12 also parses differently:** it ends the format of `f"{x:>{n}}"` with an empty
      string. Empty strings inside f-strings are left out.
    - Checked on 1,270 source files with 3.11, 3.12, 3.13 and 3.14: equal everywhere, and on
      3.13 equal to `ast.dump()`. A test pins the hash of a function with the odd cases.
    - Objects without source (`uses=` of something compiled) still hash their bytecode, which
      differs between versions.
103. **Only what is needed is built.** A missing dep used to be built before anything looked at
    what was made from it, so a machine lacking one small tool reported a finished result as
    blocked, and a reused sticky build still rebuilt its inputs. Now everything is decided
    first and building goes top-down (§5.3).
    - **Paths into other entries:** a fresh artifact can hold a path to a dep's file. If that
      entry is gone, the dep is needed after all, or the caller gets a dead path. `Path`
      fields and strings are searched for paths into the store. The contents of files are
      not: a file list naming a dep's generated file fails the tool that reads it, and
      `--rebuild` of the file list's kind repairs it. This takes a deleted entry to happen;
      `gc` keeps the deps of what it keeps.
    - **Not "all deps all the way down" for a build:** that would cover file lists, but a small
      report over finished bitstreams would then rebuild every missing netlist below them.
    - **Failures:** a failed dep blocks only what waited for it. Whether it blocked an up to
      date artifact would otherwise depend on which came first.
    - **`--rebuild` still reaches everything below a request,** needed or not, and what depends
      on it waits for it. A dep that is merely missing isn't rebuilt by a bare `--rebuild`.
    - **The warning about reusing a stale sticky dep stays,** even when nothing runs: it is the
      only sign that a fresh artifact rests on an old one.
    - Compared with 1.0.0 on 4,000 runs over random graphs, edits, deletions, failures and
      options: the same results, except where 1.0.0 was blocked by a dep nobody needed; 17%
      fewer builds; nothing built twice.
104. **Paths relative to the store.** An entry is at the same place within every store, since
    ids and fps don't depend on the machine. A path from one entry to another is therefore
    valid everywhere, if it is written relative.
    - **`Path` fields into another entry** are stored as `store:<id>/<fp>/...`. They were
      `root:build/store/...`, right only for the default store, and absolute for any other.
      Old entries are still read.
    - **`rel()` leaves paths outside the project and the store alone.** `../../../../../opt/x` would
      be no better than `/opt/x`, and a file list mixes sources with PDK files.
    - **`rel()` refuses relative paths** rather than guess what they are relative to.
    - **`$XFLOW_STORE` is the directory of the entries,** not `$CROSSFLOW_STORE` (one level up):
      that is what paths are written against.
    - **Not rewritten automatically:** pycrossflow can't know which strings in a tool's output
      are paths, and changing files after the tool is done could break them.
105. **`xflow check` is a command.** It works on what is stored, so a long build made earlier can be
    checked without running it again. It looks where a dependent would: at the fields and the
    files they point to. Logs and reports nobody reads are full of harmless paths.
    - **The home directory counts too,** as tools and PDKs often live there. `/nix/store` doesn't:
      its paths name their contents.
    - **Symlinks** with an absolute target are findings; what they link to isn't followed.
    - It reads about 1.5 GB/s.
    - Tried with Verilator 5.054: a simulator built from a `rel()` file list has no findings and
      runs after the project is moved. Built from absolute paths, six of its files name them,
      the binary included.

## Fixes in 1.2.1

106. **`gc` is refused while the store is in use.** It took each id's lock in turn, so it waited for
    a running build and then deleted the result, which wasn't there when it had marked what to
    keep. It also deleted entries a running build or action was still reading (fresh, but not the
    `latest`, after sources were changed back), and the work folder of a running action.
    - **One lock for the store:** runs and actions hold it together, from choosing entries until
      they are done, and gc needs it alone. The locks per id only cover the entries being
      built, not those being read.
    - **Refused rather than waiting:** a build can take hours, and so can an action that keeps a
      GUI open.
    - **Dry runs don't take it.** They write nothing, and read each entry at once.
    - A store that can't be written isn't locked, so finished results can still be used from it.
107. **A file outside the project counts under the path it was asked for by.** All files were hashed
    under their path relative to the project, so `/opt/pdk/x.lib` became `../../opt/pdk/x.lib`, and
    the fp depended on where the project was.
    - **Absolute pattern, absolute path; relative pattern, relative path.** `../ip/*.sv` means a
      folder next to the project, wherever both are, so it stays as it was.
    - **Files in the project stay relative,** also when an absolute pattern finds them. The pattern
      itself is part of the id, so such ids still differ between checkouts. Rewriting it would
      change ids, and with them lose the sticky builds stored under them.
    - The price is that builds using such files become stale once.
108. **Leftovers from before 1.0 are gone:** the hidden `--force`, the warning about `.crossflow/`, and
    opening folders on Windows, where the store can't work (it needs `fcntl`).

## Sharing heavy results (1.3)

109. **A result that is used becomes the `latest`.** `gc` keeps what `latest` reaches, which was the
    build made last. After a change was undone, that wasn't what the sources make, so `gc` deleted
    the fresh result and kept the other. Outdated and stale builds that are reused are the latest
    already. Dry runs write nothing, and a store that can't be written still works.
110. **Other machines are named on the command line only,** never in the project. The project and its
    flow code are the same everywhere, so they can't say who is in charge; and who uses which
    machine differs between people.
111. **One tag, `heavy`.** Asking other machines costs a connection, and copying costs time, which
    doesn't pay for what is built in seconds. The project knows which rules take hours. Without
    `--workers` or `--on` the tag does nothing, and it isn't part of any hash.
112. **Only exact results are fetched.** Hashes say whether a result fits; nobody has to know which
    checkout is newer, and git isn't involved. Outdated or stale results of other machines would
    need a policy of their own.
    - **An exact result elsewhere beats an old one here,** as it is what a rebuild would give.
    - **A build that goes on elsewhere is waited for:** it started earlier, so it is done earlier.
113. **`--on` compares fps before it builds.** The other machine plans the same points and tells what
    each artifact would be made of. This finds everything a rebuild would be based on, in a
    fraction of a second, and can name the difference. Comparing the whole projects would refuse
    over files that don't matter.
    - **Sources aren't sent.** Two people's changes on a worker would overwrite each other. How the
      checkouts are kept the same is up to the user.
    - **Reused builds are pinned.** An fp depends on which build of a sticky dep was chosen, so
      that is decided once, here, and the worker is told.
114. **No server.** Workers run a command per request (`python -m pycrossflow.share.agent`), and only
    the runs asked for stay, each in a session of its own. There is nothing to install, start or
    update besides the project's venv. Fetching needs only `sh`, `tar` and `flock`.
    - A run is named after what it is to build, so the same command finds it again.
    - Whether a run goes on is told by a lock it holds, which the kernel drops when it dies.
115. **What a result names comes along.** On one machine, a file list may point into another entry,
    which is there. So a copy brings the entries that its fields and files name.
116. **Absolute paths of the other machine are a warning.** Most do no harm (debug info, a comment), and
    refusing would throw away hours of work.
117. **All of this is in `pycrossflow/share/`, `xflow check` included.** The core asks a `source` for a
    result in two places (before building, and before reusing an old one) and can be told which old
    builds to use (`pins`).
    - **The size limit is a test:** 2,300 lines without the command line and `share/`. The spec said
      ~2,050 while the core had grown to 2,250. A number nobody checks isn't a limit.

## Many runs on many machines (1.4)

118. **Runs from elsewhere share a machine's capacities.** Each `xflow` counts for itself, which is fine
    for one person. But with `--on`, two people who don't see each other would start two
    implementations where there is memory for one.
    - **First come, first served, without overtaking.** A small build could use a gap in front of a
      big one that waits, but then the big one may never start. The gap costs some time once.
    - **Locked files, no server:** who dies frees what it held. In `/tmp`, as it is the machine
      that is shared, not a checkout.
    - **Only for `--on`.** Builds started normally neither wait nor are counted; nothing changes for a
      project on one machine. `--on .` is the way to take part.
119. **`ram` is counted like `cpu`,** by default all there is. Memory is what limits big synthesis runs,
    and the flow code can't know how much each machine has.
120. **`--on` with several machines takes the first that is free,** in the order given, so the order is a
    preference and the choice can be foreseen. A command stays on one machine: its artifacts depend
    on each other, and splitting it would mean copying them back and forth. Two commands are two
    choices.
    - It looks at what is in use now, not at how long that will take. Nobody knows that.
121. **`xflow runs` can stop anybody's run.** Who may log in to the machine could kill it anyway. Ctrl+C
    only stops one's own, since the person may not know that it was joined.

## Several people (2.0)

122. **What several people share is a folder, the hub,** besides everybody's own store. Without one, each
    command would have to ask every colleague's machine, which may be off, and they'd need access to
    each other's accounts.
    - **No server and no pycrossflow there:** `sh`, `tar` and `flock` over SSH, as for workers. There is
      nothing to install, keep running or upgrade; the folder has a format number instead.
    - **An option of its own** rather than one more worker: it is written to, and it isn't a checkout.
123. **A command gives the hub all heavy results that it used,** not only those it built. So there is an
    answer to "I built it yesterday, how do you get it?": the same command with `--hub`. A command of
    its own for this would need the same arguments and the same planning.
124. **Entries on a hub never change.** Two builds of the same fp may differ in detail (seeds, dates).
    Replacing one would leave others with results that don't fit together. When results have to
    change, that is what a rule's `version=` is for.
125. **Claims that run out,** instead of locks: a lock lives as long as its connection, and a laptop's
    connection breaks many times during a build of six hours. 10 minutes is long enough for a break
    and short enough to wait out after a crash.
    - **`--on` claims all or nothing.** Two commands that each held a part of what the other needs would
      wait forever.
    - **One command's, not one person's,** so that two terminals wait for each other like two people do.
      A command that was killed is known by its process number, so nobody waits for themselves.
    - **With `--detach` for a day,** as nobody is left to renew it and workers contact nobody. If that is
      too long, `--rebuild KIND` doesn't wait.
126. **A hub is cleaned by age,** not by what is reachable: it can't know what people's projects still
    need. Fetching something counts as use, also of the entries that it names; else a report could
    stay while the netlist it points to goes.
127. **A copy is unpacked first and put in its place by a second command,** once both ends have said that
    it was complete. `tar` alone isn't enough: GNU tar takes a stream that was cut off between two
    files for a whole one (9 of 117 cuts tried).
128. **Set aside until somebody needs it:** licences counted over all machines (a flow can do it with
    `hold`), copying sources to workers (`git` and `rsync` do), one sweep on many machines, moving a
    run to another machine when one dies, and rights within a hub (whoever writes there is trusted).

## Proposed

These seem useful but were left out to stay minimal (§1.7).

- **Persistent file-hash cache** across invocations, keyed by `(path, size, mtime_ns)`. §5.2
  allows it; it matters for large RTL trees.
- **A way to stream command output to the terminal,** such as `xflow get -v`. Since v0.3,
  failures show the log tail, and `tail -f` on `crossflow.log` follows a running job.
- **Fail-fast mode** (`--no-keep-going`).
- **Fair scheduling within a command,** so that small jobs filling the queue can't starve a big
  one (today's backfill can; the queue for `--on` doesn't).
- **Re-evaluating `Axis` callables per API call** in long-lived Python sessions.
- **A deeper `--dry` for dynamic deps,** for example assuming every pending `c.value()` dep
  fails its check, to show the whole seed loop.
- **`xflow gc --dry`,** and age-based retention of stale entries.
- **A warning for implied values that get skipped** because the explicit selection made
  them invalid (decision 10).
- **Actions over sweeps** (v0.3 actions take one point).
- **Reusable library flows** shared between projects: these need namespacing of kind names and
  config keys.
- **A Sphinx directive** rendering `flow.describe()`, outside the core.
