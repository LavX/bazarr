"""Bazarr+ plugin SDK: the contract between a plugin and the Bazarr+ host.

A plugin subclasses the base class of its kind (for translators,
:class:`bazarr_plugin_sdk.translator.v1.TranslatorPlugin`), raises
:class:`PluginError` for failures the host should act on, and reports progress,
holds, usage and checkpoints through the :class:`PluginContext` it receives.
The wire between worker and host is private to this package and Bazarr+; the
Python interface of each kind is the contract.

Standard library only.
"""

__version__ = "0.2.0"

from ._protocol.frames import PROTOCOL_MAJOR, PROTOCOL_MINOR
from .context import PluginContext
from .errors import (
    BUDGET_EXCEEDED,
    CONFLICT,
    DENIED,
    ERROR_CODES,
    NOT_FOUND,
    TIMEOUT,
    PluginError,
)
from .host import HostClient

__all__ = [
    "BUDGET_EXCEEDED",
    "CONFLICT",
    "DENIED",
    "ERROR_CODES",
    "HostClient",
    "NOT_FOUND",
    "PROTOCOL_MAJOR",
    "PROTOCOL_MINOR",
    "PluginContext",
    "PluginError",
    "TIMEOUT",
    "__version__",
]
