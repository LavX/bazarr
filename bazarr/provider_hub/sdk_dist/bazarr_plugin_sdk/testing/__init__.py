"""Test helpers for plugin authors: a fake host and the conformance suite."""

from .conformance import (
    ConformanceError,
    run_conformance,
    run_extension_conformance,
    run_post_processor_conformance,
    run_subtitle_provider_conformance,
    run_workflow_conformance,
)
from .host import (
    FakeHostState,
    Host,
    HostCallHandler,
    HostFailure,
    LoopbackHost,
    ProcessHost,
    Response,
    default_host_calls,
)

__all__ = [
    "ConformanceError",
    "FakeHostState",
    "Host",
    "HostCallHandler",
    "HostFailure",
    "LoopbackHost",
    "ProcessHost",
    "Response",
    "default_host_calls",
    "run_conformance",
    "run_extension_conformance",
    "run_post_processor_conformance",
    "run_subtitle_provider_conformance",
    "run_workflow_conformance",
]
