"""The Flow object, project loading and the Python API."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from .config import ConfigError, Group, Params, Schema


class Flow:
    """The project: config classes, artifact kinds, rules and resource capacities."""

    def __init__(self, resources: dict[str, int] | None = None):
        self.resources = {"cpu": os.cpu_count() or 1, **(resources or {})}
        caller = sys._getframe(1).f_globals.get("__file__")
        self.root = Path(caller).resolve().parent if caller else Path.cwd()
        self._configs: list[type] = []
        self._schema: Schema | None = None

    def config(self, cls: type) -> type:
        """Class decorator registering a group root (direct `Group` subclass) or a `Params` class."""
        if not (isinstance(cls, type) and (Group in cls.__bases__ or Params in cls.__bases__)):
            raise ConfigError(f"@flow.config expects a direct subclass of Group or Params, got {cls!r}")
        if self._schema is not None:
            raise ConfigError(f"{cls.__name__} registered after the project finished loading")
        self._configs.append(cls)
        return cls

    def schema(self) -> Schema:
        """The validated schema; built (and validated) once, when first needed."""
        if self._schema is None:
            self._schema = Schema(self._configs)
        return self._schema
