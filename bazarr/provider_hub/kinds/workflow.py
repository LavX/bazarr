# coding=utf-8
"""The workflow kind: plugin-owned multi-step subtitle pipeline executors."""

from __future__ import annotations

from . import WORKFLOW, register_kind
from .live import LiveWorkerKind

WORKFLOW_KIND_API = "bazarr.workflow.v1"


class WorkflowKind(LiveWorkerKind):
    name = WORKFLOW
    kind_api = WORKFLOW_KIND_API
    kind_apis = frozenset({WORKFLOW_KIND_API})
    noun = "workflow"
    keeps_data = True
    public_ops = frozenset({"describe", "match", "run"})


WORKFLOW_KIND = register_kind(WorkflowKind())
