# Decisions

These are the judgment calls made while implementing SPEC.md v0.2. Where the spec was
ambiguous, the simplest option consistent with §1 was chosen. Things that seemed missing
but weren't built are listed under [Proposed](#proposed).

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
      part of the AST.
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
48. **`gc`** takes each id's lock while sweeping it. It removes whole id directories that have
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

## Proposed

These seem useful but were left out to stay minimal (§1.7).

- **Persistent file-hash cache** across invocations, keyed by `(path, size, mtime_ns)`. §5.2
  allows it; it matters for large RTL trees.
- **A way to echo command output to the terminal,** such as `xflow get -v` or
  `sh(echo=True)`, and showing the tail of `crossflow.log` when a job fails.
- **Fail-fast mode** (`--no-keep-going`).
- **Fair scheduling,** so that small jobs filling the queue can't starve a big one (today's
  backfill can).
- **Re-evaluating `Axis` callables per API call** in long-lived Python sessions.
- **A deeper `--dry` for dynamic deps,** for example assuming every pending `c.value()` dep
  fails its check, to show the whole seed loop.
- **`xflow gc --dry`,** and age-based retention of stale entries.
- **A warning for implied values that get skipped** because the explicit selection made
  them invalid (decision 10).
- **A row/table helper in the Python API** that matches the CLI output.
