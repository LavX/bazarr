# coding=utf-8
"""The notifier kind: plugins that deliver Bazarr+ notifications."""

from __future__ import annotations

from . import NOTIFIER, register_kind
from .live import LiveWorkerKind

NOTIFIER_KIND_API = "bazarr.notifier.v1"


class NotifierKind(LiveWorkerKind):
    name = NOTIFIER
    kind_api = NOTIFIER_KIND_API
    kind_apis = frozenset({NOTIFIER_KIND_API})
    noun = "notifier"
    public_ops = frozenset({"describe", "send"})


NOTIFIER_KIND = register_kind(NotifierKind())
