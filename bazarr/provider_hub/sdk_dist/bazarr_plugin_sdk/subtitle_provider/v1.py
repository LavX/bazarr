"""The ``bazarr.subtitle_provider.v1`` kind.

An optional schema-2 subtitle provider subclasses :class:`SubtitleProviderPlugin`
and is named as the runtime entry of its ``plugin.json`` manifest. Unlike legacy
schema-1 providers, it needs no direct subliminal or Bazarr+ internal imports:
each method speaks JSON over the framed worker protocol.

Each method may be a plain function or a coroutine function. ``search``,
``download``, and ``test`` may declare a ``secrets`` parameter (or ``**kwargs``)
to receive the call's configured secrets; when a plugin does not use secrets, it
may omit the parameter. ``describe``, ``validate``, and the five lifecycle hooks
never receive secrets (``secrets=False``). Any method that declares ``ctx``
receives the call's :class:`~bazarr_plugin_sdk.context.PluginContext`.
"""

from __future__ import annotations

from typing import Any, ClassVar, TypedDict

from ..context import PluginContext
from ..kinds import KindSpec, MethodSpec, lifecycle_methods

KIND_API = "bazarr.subtitle_provider.v1"


class SubtitleLanguage(TypedDict, total=False):
    """Language payload matching the host's ``language_to_payload()`` format."""

    alpha3: str | None
    alpha2: str | None
    country_alpha2: str | None
    script: str | None
    basename: str | None
    ietf: str | None
    hi: bool
    forced: bool


class _SubtitleCandidateRequired(TypedDict):
    id: str
    # Accepts a string IETF tag (for example "en" or "pt-BR") or a SubtitleLanguage dict with "alpha3".
    language: str | dict[str, Any]


class SubtitleCandidate(_SubtitleCandidateRequired, total=False):
    provider: str
    provider_payload: dict[str, Any]
    release_info: str
    filename: str
    uploader: str
    matches: list[str]
    score: float
    # Top-level boolean flags are normalized into the nested language payload by the host.
    hearing_impaired: bool
    hi: bool
    forced: bool
    page_link: str
    format: str


class SubtitleDownloadResult(TypedDict, total=False):
    content_b64: str
    content: str
    archive_b64: str
    empty: bool
    format: str
    encoding: str


class SubtitleProviderPlugin:
    """Base class of a schema-2 subtitle provider plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    # Maximum concurrent calls this worker accepts. The host never exceeds it.
    max_in_flight: ClassVar[int] = 4

    def describe(self) -> dict[str, Any]:
        """Return optional provider metadata (for example supported languages or video types)."""
        return {}

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Validate ``config`` without network calls."""
        return {"valid": True, "errors": []}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any] | None = None,
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Verify readiness or connectivity against ``config``."""
        return {"ok": True, "message": "Ready"}

    async def search(
        self,
        video: dict[str, Any],
        languages: list[dict[str, Any]],
        config: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        secrets: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Search for subtitles matching ``video`` and ``languages``.

        Each item in ``languages`` is a :class:`SubtitleLanguage`-shaped object
        with keys ``alpha3``, ``alpha2``, ``country_alpha2``, ``script``,
        ``basename``, ``ietf`` (``str | None``), ``hi`` (``bool``), and
        ``forced`` (``bool``).

        Return a list of candidate objects (or ``{"candidates": [...]}``). Each
        candidate's ``language`` may be a string IETF tag or a
        :class:`SubtitleLanguage` dict containing ``alpha3``.
        """
        raise NotImplementedError

    async def download(
        self,
        subtitle: dict[str, Any],
        config: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        secrets: dict[str, Any] | None = None,
    ) -> SubtitleDownloadResult | dict[str, Any]:
        """Download ``subtitle`` and return a result object.

        ``subtitle["language"]`` uses the same :class:`SubtitleLanguage` object
        shape passed to :meth:`search`. The returned mapping typically carries
        ``content_b64``, ``content``, ``archive_b64``, or ``empty``.
        """
        raise NotImplementedError

    async def on_install(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called after the plugin is installed. Receives no secrets."""
        return None

    async def on_upgrade(self, from_version: str, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called after upgrading from ``from_version``. Receives no secrets."""
        return None

    async def on_uninstall(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called when the plugin is uninstalled. Receives no secrets."""
        return None

    async def on_enable(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called when the plugin is enabled. Receives no secrets."""
        return None

    async def on_disable(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called when the plugin is disabled. Receives no secrets."""
        return None


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="subtitle_provider",
    major=1,
    minor=0,
    base_class=SubtitleProviderPlugin,
    methods={
        "describe": MethodSpec("describe", secrets=False, optional=True),
        "validate": MethodSpec("validate", ("config",), secrets=False, optional=True),
        "test": MethodSpec("test", ("config",), secrets=True, optional=True),
        "search": MethodSpec("search", ("video", "languages", "config"), secrets=True),
        "download": MethodSpec("download", ("subtitle", "config"), secrets=True),
        **lifecycle_methods(),
    },
)

__all__ = [
    "KIND_API",
    "SPEC",
    "SubtitleCandidate",
    "SubtitleDownloadResult",
    "SubtitleLanguage",
    "SubtitleProviderPlugin",
]
