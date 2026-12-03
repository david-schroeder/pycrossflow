"""Terminal output for the CLI: styles, tables whose columns line up, and long values in brief.

Styles apply only when the stream is a terminal (and NO_COLOR is unset; FORCE_COLOR forces
them), so pipes, files and the web UI get plain text. Tables are trimmed to the terminal's
width when they are shown on one, and left whole otherwise.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, TextIO

_SGR = {"head": "1;36", "bold": "1", "dim": "2", "ok": "32", "warn": "33", "bad": "31", "run": "34", "key": "36"}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# statuses and actions by the colour they get
TONES = {"fresh": "ok", "built": "ok", "use": "ok", "stale": "warn", "reused": "warn", "reuse": "warn",
         "failed": "bad", "blocked": "bad", "missing": "run", "pending": "run", "build": "run",
         "n/a": "dim", "infeasible": "dim"}


def colors(stream: TextIO | None = None) -> bool:
    """Whether to style text written to `stream` (default: the current stdout)."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE"):
        return True
    s = stream or sys.stdout
    return bool(getattr(s, "isatty", lambda: False)()) and os.environ.get("TERM") != "dumb"


def style(text: str, name: str | None, stream: TextIO | None = None) -> str:
    """`text` in style `name` (head, bold, dim, ok, warn, bad, run, key), if styling is on."""
    return f"\x1b[{_SGR[name]}m{text}\x1b[0m" if name and text.strip() and colors(stream) else text


def status(text: str, stream: TextIO | None = None) -> str:
    """A status such as "fresh -> use", each word in the colour of its tone."""
    return re.sub(r"[\w/]+", lambda m: style(m.group(), TONES.get(m.group()), stream), text)


def head(text: str) -> str:
    """A section header."""
    return style(text, "head")


def width() -> int | None:
    """The terminal's width, or None when stdout isn't one (then nothing is trimmed)."""
    return shutil.get_terminal_size((100, 24)).columns if colors() or sys.stdout.isatty() else None


Cell = str | tuple[str, str | None]   # text, or (text, style); style "status" colours each word


def table(rows: list[list[Cell] | str], header: list[str] | None = None, indent: int = 2) -> str:
    """Rows as aligned columns; a row that is a plain string is a heading inside the table (its
    columns stay aligned with the rest). On a terminal too narrow for them, the last column is cut
    first (to 24 characters), then the widest others (to 10, or their header), marked with …;
    elsewhere nothing is cut."""
    headings = {i: r for i, r in enumerate(rows) if isinstance(r, str)}
    rows = [r for r in rows if not isinstance(r, str)]
    plain = [[c if isinstance(c, str) else c[0] for c in r] for r in rows]
    styles = [[None if isinstance(c, str) else c[1] for c in r] for r in rows]
    if header:
        plain.insert(0, header)
        styles.insert(0, ["dim"] * len(header))
    if not plain:
        return ""
    n = max(len(r) for r in plain)
    for r, s in zip(plain, styles):
        r += [""] * (n - len(r))
        s += [None] * (n - len(s))
    body = plain[1:] if header else plain
    keep = [i for i in range(n) if any(r[i] for r in body)] or [0]   # columns empty in every row go
    plain = [[r[i] for i in keep] for r in plain]
    styles = [[s[i] for i in keep] for s in styles]
    n = len(keep)
    w = [max(len(r[i]) for r in plain) for i in range(n)]
    room = width()
    if room:   # the last column (often free text) gives way first, then the widest others
        room -= indent + 2 * (n - 1)
        floor = lambda i: min(w[i], max(10, len(plain[0][i]) if header else 0))
        w[-1] = max(min(w[-1], 24, ), w[-1] - max(0, sum(w) - room))
        while sum(w) > room and any(w[i] > floor(i) for i in range(n - 1)):
            i = max(range(n - 1), key=lambda j: w[j] - floor(j))
            w[i] = max(floor(i), w[i] - (sum(w) - room))
        if sum(w) > room:
            w[-1] = max(floor(n - 1), room - sum(w[:-1]))
    cut = lambda t, k: t if len(t) <= k else t[: max(1, k - 1)] + "…"
    out = []
    paint = lambda t, name: status(t) if name == "status" else style(t, name)
    for r, s in zip(plain, styles):
        cells = [paint(cut(t, w[i]), s[i]) + " " * (w[i] - len(cut(t, w[i]))) for i, t in enumerate(r)]
        out.append((" " * indent + "  ".join(cells)).rstrip())
    for i in sorted(headings):   # back in place (after the header line, if any)
        out.insert(i + (1 if header else 0), " " * max(0, indent - 2) + style(headings[i], "dim"))
    return "\n".join(out)


def fmt(v: Any, rel: Any = str) -> str:
    """A config or field value as the CLI shows it: strings quoted, paths as `rel(path)`."""
    if isinstance(v, Path):
        return rel(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(fmt(x, rel) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{k!r}: {fmt(x, rel)}" for k, x in v.items()) + "}"
    return repr(v)


def brief(v: Any, rel: Any = str, limit: int = 60) -> tuple[str, bool]:
    """`fmt(v)`, or when longer than `limit` a summary such as "[15 entries]", "{8 keys}" or a
    cut string; and whether it was shortened."""
    full = fmt(v, rel)
    if len(full) <= limit:
        return full, False
    if isinstance(v, (list, tuple)):
        first = fmt(v[0], rel) if v else ""
        return (f"[{len(v)} entries: {first}, …]" if len(first) < limit - 20 else f"[{len(v)} entries]"), True
    if isinstance(v, dict):
        return f"{{{len(v)} keys: {', '.join(repr(k) for k in list(v)[:3])}{', …' if len(v) > 3 else ''}}}", True
    return full[: limit - 12] + f"… ({len(full)} chars)", True


def items(v: Any, rel: Any = str) -> str:
    """A value in full, one entry per line (for querying one value): lists line by line, dicts as
    aligned key/value rows, anything else as is."""
    if isinstance(v, (list, tuple)):
        return "\n".join(rel(x) if isinstance(x, Path) else x if isinstance(x, str) else fmt(x, rel) for x in v)
    if isinstance(v, dict):
        return table([[str(k), rel(x) if isinstance(x, Path) else x if isinstance(x, str) else fmt(x, rel)]
                      for k, x in v.items()], indent=0)
    return rel(v) if isinstance(v, Path) else v if isinstance(v, str) else fmt(v, rel)
