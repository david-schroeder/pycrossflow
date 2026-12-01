"""pycrossflow: parameter-space design flows."""
from .config import VERSION as __version__
from .config import Axis, ConfigError, FlowError, Group, Params, Point
from .engine import sh
from .flow import Flow, load
from .rules import Artifact, CommandFailed, Dep, Infeasible, NotApplicable, Outcome

__all__ = ["Artifact", "Axis", "CommandFailed", "ConfigError", "Dep", "Flow", "FlowError", "Group",
           "Infeasible", "NotApplicable", "Outcome", "Params", "Point", "load", "sh", "__version__"]
