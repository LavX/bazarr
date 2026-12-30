"""The ``egress_proxy`` plugin kind (``bazarr.egress_proxy.v1``)."""

from .v1 import (
    EGRESS_MODES,
    EGRESS_STATES,
    KIND_API,
    SPEC,
    EgressProxyPlugin,
    EgressRouteSpec,
    EgressStatus,
    TestResult,
)

__all__ = [
    "EGRESS_MODES",
    "EGRESS_STATES",
    "EgressProxyPlugin",
    "EgressRouteSpec",
    "EgressStatus",
    "KIND_API",
    "SPEC",
    "TestResult",
]
