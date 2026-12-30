"""The ``bazarr.ocr_engine.v1`` kind for pluggable bitmap-subtitle OCR engines."""

from __future__ import annotations

from typing import Any, ClassVar

from .._worker_base import StandardWorkerPlugin, standard_worker_methods
from ..context import PluginContext
from ..kinds import KindSpec

KIND_API = "bazarr.ocr_engine.v1"


class OcrEnginePlugin(StandardWorkerPlugin):
    """Base class of an image-subtitle OCR engine plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    max_in_flight: ClassVar[int] = 2

    async def recognize(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Recognize text from image subtitle inputs and return the resulting cues or text."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="ocr_engine",
    major=1,
    minor=0,
    base_class=OcrEnginePlugin,
    methods=standard_worker_methods("recognize"),
)

__all__ = ["KIND_API", "SPEC", "OcrEnginePlugin"]
