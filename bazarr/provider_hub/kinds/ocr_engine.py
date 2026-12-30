# coding=utf-8
"""The OCR-engine kind: plugins that convert bitmap subtitles to text."""

from __future__ import annotations

from . import OCR_ENGINE, register_kind
from .live import LiveWorkerKind

OCR_ENGINE_KIND_API = "bazarr.ocr_engine.v1"


class OcrEngineKind(LiveWorkerKind):
    name = OCR_ENGINE
    kind_api = OCR_ENGINE_KIND_API
    kind_apis = frozenset({OCR_ENGINE_KIND_API})
    noun = "OCR engine"
    public_ops = frozenset({"describe", "recognize"})


OCR_ENGINE_KIND = register_kind(OcrEngineKind())
