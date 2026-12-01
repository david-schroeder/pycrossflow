"""Shared helpers for the example's stub tools (stand-ins for real EDA tools)."""
import hashlib
import os
import sys


def log_call(tool):
    """Append one line per invocation to $STUB_LOG, if set (used to count builds)."""
    if os.environ.get("STUB_LOG"):
        with open(os.environ["STUB_LOG"], "a") as f:
            f.write(f"{tool} {' '.join(sys.argv[1:])}\n")


def digest(*parts):
    """Deterministic small integer from strings."""
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:6], 16)
