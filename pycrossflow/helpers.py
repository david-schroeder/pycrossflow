"""Helpers for project code that the core doesn't use: tool versions."""
from __future__ import annotations

import functools
import subprocess


@functools.cache
def tool_version(*cmd: str) -> str:
    """The first non-empty line `cmd` prints (stdout, then stderr), or "missing" if it can't run
    or prints nothing. For the derived values of a tools params class (spec §9.6), so that
    upgrading a tool changes exactly the artifacts that read its version:

        @property
        def questa(self) -> str:
            return tool_version("vsim", "-version")

    Cached per process, since a sweep reads it at every point; `load()` clears the cache.
    """
    try:
        p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return "missing"
    for line in (p.stdout + p.stderr).splitlines():
        if line.strip():
            return line.strip()
    return "missing"
