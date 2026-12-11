"""The ``bazarr.transcriber.v1`` kind.

A transcriber plugin subclasses :class:`TranscriberPlugin` and is named as the
runtime entry of its manifest. Each method may be a plain function or a
coroutine function; plain functions run in a worker thread so blocking HTTP or
audio extraction calls never stall the event loop that answers cancel and
heartbeat frames.

``options`` and ``test`` receive ``secrets`` as a separate keyword argument;
``detect_language`` and ``transcribe`` receive them under ``request["secrets"]``.
A method that declares a ``ctx`` parameter receives the call's
:class:`~bazarr_plugin_sdk.context.PluginContext`.
"""

from __future__ import annotations

from typing import Any, ClassVar

from ..context import PluginContext
from ..kinds import KindSpec, MethodSpec

KIND_API = "bazarr.transcriber.v1"


class TranscriberPlugin:
    """Base class of a transcriber plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    # Default to one transcription call at a time to avoid overloading Whisper servers.
    max_in_flight: ClassVar[int] = 1

    def describe(self) -> dict[str, Any]:
        """Return runtime capabilities: supported languages, API modes, and limits."""
        raise NotImplementedError

    def validate(self, config: dict[str, Any]) -> dict[str, Any]:
        """Normalize and validate ``config`` without network calls."""
        return config

    async def options(
        self,
        field: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> list[dict[str, Any]]:
        """Return live choices for a settings field, such as available models."""
        return []

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Test connectivity and server capabilities against the given config."""
        raise NotImplementedError

    async def detect_language(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Detect the primary spoken language of the given media file."""
        raise NotImplementedError

    async def transcribe(
        self,
        request: dict[str, Any],
        ctx: PluginContext,
    ) -> dict[str, Any]:
        """Extract audio and transcribe (or translate to English) into SRT subtitles."""
        raise NotImplementedError

    async def download_model(
        self,
        model: str,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Download a local model into the plugin's persistent data directory."""
        raise NotImplementedError

    async def delete_model(
        self,
        model: str,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Remove a previously downloaded local model from the plugin's data directory."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="transcriber",
    major=1,
    minor=0,
    base_class=TranscriberPlugin,
    methods={
        "describe": MethodSpec("describe"),
        "validate": MethodSpec("validate", ("config",)),
        "options": MethodSpec("options", ("field", "config"), secrets=True),
        "test": MethodSpec("test", ("config",), secrets=True),
        "detect_language": MethodSpec(
            "detect_language", ("request",), embed_secrets_in="request"
        ),
        "transcribe": MethodSpec(
            "transcribe", ("request",), embed_secrets_in="request"
        ),
        "download_model": MethodSpec("download_model", ("model", "config")),
        "delete_model": MethodSpec("delete_model", ("model", "config")),
    },
)

__all__ = ["KIND_API", "SPEC", "TranscriberPlugin"]
