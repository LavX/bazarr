# coding=utf-8
"""The post-processor kind: plugins that transform subtitle content in memory."""

from __future__ import annotations

from . import POST_PROCESSOR, register_kind
from .live import LiveWorkerKind

POST_PROCESSOR_KIND_API = "bazarr.post_processor.v1"


class PostProcessorKind(LiveWorkerKind):
    name = POST_PROCESSOR
    kind_api = POST_PROCESSOR_KIND_API
    kind_apis = frozenset({POST_PROCESSOR_KIND_API})
    noun = "post-processor"
    public_ops = frozenset({"describe", "process"})


POST_PROCESSOR_KIND = register_kind(PostProcessorKind())
