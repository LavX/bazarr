"""Bazarr+ plugin SDK: the contract between a plugin and the Bazarr+ host.

A plugin subclasses the base class of its kind (such as
:class:`bazarr_plugin_sdk.egress_proxy.v1.EgressProxyPlugin`,
:class:`bazarr_plugin_sdk.extension.v1.ExtensionPlugin`,
:class:`bazarr_plugin_sdk.media_source.v1.MediaSourcePlugin`,
:class:`bazarr_plugin_sdk.notifier.v1.NotifierPlugin`,
:class:`bazarr_plugin_sdk.ocr_engine.v1.OcrEnginePlugin`,
:class:`bazarr_plugin_sdk.post_processor.v1.PostProcessorPlugin`,
:class:`bazarr_plugin_sdk.sync_engine.v1.SyncEnginePlugin`,
:class:`bazarr_plugin_sdk.workflow.v1.WorkflowPlugin`,
:class:`bazarr_plugin_sdk.subtitle_provider.v1.SubtitleProviderPlugin`,
:class:`bazarr_plugin_sdk.translator.v1.TranslatorPlugin`, or
:class:`bazarr_plugin_sdk.transcriber.v1.TranscriberPlugin`), raises
:class:`PluginError` for failures the host should act on, and interacts with
the host through :class:`PluginContext` and :class:`HostClient`. The wire
between worker and host is private to this package and Bazarr+; the Python
interface of each kind is the contract.

Standard library only.
"""

__version__ = "0.4.0"

from ._protocol.frames import PROTOCOL_MAJOR, PROTOCOL_MINOR
from .context import PluginContext
from .errors import (
    BUDGET_EXCEEDED,
    CONFLICT,
    DENIED,
    DEPENDENCY_UNAVAILABLE,
    ERROR_CODES,
    INVALID_CONFIG,
    NOT_CONFIGURED,
    NOT_FOUND,
    RATE_LIMITED,
    TIMEOUT,
    PluginError,
)
from .host import HostClient

__all__ = [
    "BUDGET_EXCEEDED",
    "CONFLICT",
    "DENIED",
    "DEPENDENCY_UNAVAILABLE",
    "ERROR_CODES",
    "HostClient",
    "INVALID_CONFIG",
    "NOT_CONFIGURED",
    "NOT_FOUND",
    "PROTOCOL_MAJOR",
    "PROTOCOL_MINOR",
    "PluginContext",
    "PluginError",
    "RATE_LIMITED",
    "TIMEOUT",
    "__version__",
]
