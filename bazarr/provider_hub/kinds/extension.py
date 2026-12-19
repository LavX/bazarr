# coding=utf-8
"""The extension kind: general-purpose plugins (notifiers, cleaners, bridges)."""

from __future__ import annotations

from . import EXTENSION, register_kind
from .live import LiveWorkerKind

EXTENSION_KIND_API = "bazarr.extension.v1"


class ExtensionKind(LiveWorkerKind):
    name = EXTENSION
    kind_api = EXTENSION_KIND_API
    kind_apis = frozenset({EXTENSION_KIND_API})
    noun = "extension"
    keeps_data = True
    public_ops = frozenset({"describe", "run"})


EXTENSION_KIND = register_kind(ExtensionKind())
