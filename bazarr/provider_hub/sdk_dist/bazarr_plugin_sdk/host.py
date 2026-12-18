"""Typed payload definitions and convenience client for Bazarr+ host capabilities.

Wraps :meth:`~bazarr_plugin_sdk.context.PluginContext.host_call` and
:meth:`~bazarr_plugin_sdk.context.PluginContext.host_call_sync` with typed
sub-clients for ``host.media.v1``, ``host.subtitles.v1``,
``host.ai_transform.v1``, ``host.plugins.v1``, ``host.jobs.v1``, and
``host.events.v1``. Standard library only and Python 3.10 compatible.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict, cast

from .context import PluginContext

HOST_MEDIA = "host.media.v1"
HOST_SUBTITLES = "host.subtitles.v1"
HOST_AI_TRANSFORM = "host.ai_transform.v1"
HOST_PLUGINS = "host.plugins.v1"
HOST_JOBS = "host.jobs.v1"
HOST_EVENTS = "host.events.v1"


class _MediaTargetRequired(TypedDict):
    media_type: str
    id: int


class MediaTarget(_MediaTargetRequired, total=False):
    arr_instance_id: int | None
    arr_instance_key: str | None


class _SubtitleRefRequired(TypedDict):
    language: str


class SubtitleRef(_SubtitleRefRequired, total=False):
    hi: bool
    forced: bool
    file_version: str | None


class _SubtitleDescriptorRequired(TypedDict):
    language: str
    hi: bool
    forced: bool
    format: str


class SubtitleDescriptor(_SubtitleDescriptorRequired, total=False):
    embedded: bool
    file_version: str | None
    combined: bool


class _MediaItemRequired(TypedDict):
    target: MediaTarget
    title: str


class MediaItem(_MediaItemRequired, total=False):
    year: int | None
    profile_id: int | None
    has_file: bool
    source_version: str | None
    audio_languages: list[str]
    subtitles: list[SubtitleDescriptor]
    missing_subtitles: list[str]


class ResolveInstanceResult(TypedDict):
    arr_instance_id: int | None


class MediaItemResult(TypedDict):
    item: MediaItem


class MediaListResult(TypedDict):
    items: list[MediaItem]


class SearchContext(TypedDict, total=False):
    is_upgrade: bool
    profile_id: int | None
    profile_options: dict[str, str]


class _PluginActionRequired(TypedDict):
    id: str
    label: str


class PluginAction(_PluginActionRequired, total=False):
    plugin_id: str
    description: str
    op: str
    media_types: list[str]
    requires_existing_subtitle: bool
    group: str
    supports_preview: bool
    formats: list[str]
    profiles: list[dict[str, str]]


class _PluginTaskScheduleRequired(TypedDict):
    type: str


class PluginTaskSchedule(_PluginTaskScheduleRequired, total=False):
    minutes: int
    hours: int
    days: int
    expression: str


class _PluginTaskRequired(TypedDict):
    id: str
    name: str
    schedule: PluginTaskSchedule


class PluginTask(_PluginTaskRequired, total=False):
    plugin_id: str


class _PluginEventSubscriptionRequired(TypedDict):
    event: str


class PluginEventSubscription(_PluginEventSubscriptionRequired, total=False):
    priority: int


class _PluginWebhookRequired(TypedDict):
    id: str


class PluginWebhook(_PluginWebhookRequired, total=False):
    plugin_id: str
    enabled: bool
    require_signature: bool
    secret_field: str
    rate_limit_per_minute: int


class _SelectableOptionRequired(TypedDict):
    id: str


class SelectableOption(_SelectableOptionRequired, total=False):
    plugin_id: str
    label: str
    description: str


class OptionSlotMetadata(TypedDict, total=False):
    label: str
    description: str


class Contributions(TypedDict, total=False):
    subtitle_actions: list[PluginAction]
    media_actions: list[PluginAction]
    tasks: list[PluginTask]
    events: list[PluginEventSubscription | str]
    webhooks: list[PluginWebhook]
    selectable_options: dict[str, list[SelectableOption]]
    option_slots: dict[str, OptionSlotMetadata]


class _ValidateResultRequired(TypedDict):
    valid: bool


class ValidateResult(_ValidateResultRequired, total=False):
    errors: list[str] | dict[str, str]
    contributions: Contributions | None
    message: str


class ProgressData(TypedDict):
    done: int
    total: int


class _ReadSubtitleResultRequired(TypedDict):
    format: str
    language: str
    hi: bool
    forced: bool


class ReadSubtitleResult(_ReadSubtitleResultRequired, total=False):
    content_b64: str
    content_file: str
    content: str
    file_version: str | None


class _WriteSubtitleResultRequired(TypedDict):
    language: str
    hi: bool
    forced: bool
    format: str


class WriteSubtitleResult(_WriteSubtitleResultRequired, total=False):
    file_version: str | None


class _TranscribeResultRequired(TypedDict):
    format: str
    language: str


class TranscribeResult(_TranscribeResultRequired, total=False):
    content_b64: str
    content_file: str


class _TranslateResultRequired(TypedDict):
    format: str
    language: str


class TranslateResult(_TranslateResultRequired, total=False):
    content_b64: str
    content_file: str


class _SearchSubtitleResultRequired(TypedDict):
    found: bool


class SearchSubtitleResult(_SearchSubtitleResultRequired, total=False):
    content_b64: str
    content_file: str
    format: str
    provider: str
    score: float


class _AiTransformResultRequired(TypedDict):
    model: str


class AiTransformResult(_AiTransformResultRequired, total=False):
    partial_error: Any
    lines: list[str]
    result_file: str


class PluginCatalog(TypedDict):
    plugins: list[dict[str, Any]]
    builtin_tools: list[str]
    regular_providers: list[str]


class PluginListResult(TypedDict):
    plugins: list[dict[str, Any]]


class _QueuedJobResultRequired(TypedDict):
    job_id: int | None


class QueuedJobResult(_QueuedJobResultRequired, total=False):
    session: str


class JobStatusResult(TypedDict):
    job_id: int
    status: str


class EmitEventResult(TypedDict):
    event: str
    queued: int


class _WebhookRequestRequired(TypedDict):
    hook_id: str
    body: dict[str, Any]


class WebhookRequest(_WebhookRequestRequired, total=False):
    body_sha256: str


class _WebhookResponseRequired(TypedDict):
    status: int


class WebhookResponse(_WebhookResponseRequired, total=False):
    body: Any


def _payload(op: str, **fields: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"op": op}
    for key, value in fields.items():
        if value is not None:
            data[key] = value
    return data


class MediaClient:
    """Sub-client for ``host.media.v1``."""

    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def resolve_instance(
        self,
        media_type: str,
        *,
        arr_instance_id: int | None = None,
        arr_instance_key: str | None = None,
        timeout: float | None = None,
    ) -> ResolveInstanceResult:
        params = _payload(
            "resolve_instance",
            media_type=media_type,
            arr_instance_id=arr_instance_id,
            arr_instance_key=arr_instance_key,
        )
        return cast(ResolveInstanceResult, cast(object, await self._ctx.host_call(HOST_MEDIA, params, timeout=timeout)))

    def resolve_instance_sync(
        self,
        media_type: str,
        *,
        arr_instance_id: int | None = None,
        arr_instance_key: str | None = None,
        timeout: float | None = None,
    ) -> ResolveInstanceResult:
        params = _payload(
            "resolve_instance",
            media_type=media_type,
            arr_instance_id=arr_instance_id,
            arr_instance_key=arr_instance_key,
        )
        return cast(ResolveInstanceResult, cast(object, self._ctx.host_call_sync(HOST_MEDIA, params, timeout=timeout)))

    async def get_item(
        self, target: MediaTarget | Mapping[str, Any], *, timeout: float | None = None
    ) -> MediaItemResult:
        return cast(
            MediaItemResult,
            cast(
                object,
                await self._ctx.host_call(HOST_MEDIA, _payload("get_item", target=dict(target)), timeout=timeout),
            ),
        )

    def get_item_sync(
        self, target: MediaTarget | Mapping[str, Any], *, timeout: float | None = None
    ) -> MediaItemResult:
        return cast(
            MediaItemResult,
            cast(
                object, self._ctx.host_call_sync(HOST_MEDIA, _payload("get_item", target=dict(target)), timeout=timeout)
            ),
        )

    async def list_items(
        self,
        *,
        media_types: Sequence[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        profile_ids: Sequence[int] | None = None,
        missing_only: bool | None = None,
        timeout: float | None = None,
    ) -> MediaListResult:
        params = _payload(
            "list_items",
            media_types=list(media_types) if media_types is not None else None,
            limit=limit,
            offset=offset,
            profile_ids=list(profile_ids) if profile_ids is not None else None,
            missing_only=missing_only,
        )
        return cast(MediaListResult, cast(object, await self._ctx.host_call(HOST_MEDIA, params, timeout=timeout)))

    def list_items_sync(
        self,
        *,
        media_types: Sequence[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        profile_ids: Sequence[int] | None = None,
        missing_only: bool | None = None,
        timeout: float | None = None,
    ) -> MediaListResult:
        params = _payload(
            "list_items",
            media_types=list(media_types) if media_types is not None else None,
            limit=limit,
            offset=offset,
            profile_ids=list(profile_ids) if profile_ids is not None else None,
            missing_only=missing_only,
        )
        return cast(MediaListResult, cast(object, self._ctx.host_call_sync(HOST_MEDIA, params, timeout=timeout)))


class SubtitlesClient:
    """Sub-client for ``host.subtitles.v1``."""

    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def read(
        self,
        target: MediaTarget | Mapping[str, Any],
        subtitle_ref: SubtitleRef | Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> ReadSubtitleResult:
        params = _payload("read", target=dict(target), subtitle_ref=dict(subtitle_ref))
        return cast(
            ReadSubtitleResult, cast(object, await self._ctx.host_call(HOST_SUBTITLES, params, timeout=timeout))
        )

    def read_sync(
        self,
        target: MediaTarget | Mapping[str, Any],
        subtitle_ref: SubtitleRef | Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> ReadSubtitleResult:
        params = _payload("read", target=dict(target), subtitle_ref=dict(subtitle_ref))
        return cast(ReadSubtitleResult, cast(object, self._ctx.host_call_sync(HOST_SUBTITLES, params, timeout=timeout)))

    @staticmethod
    def _write_params(
        target: MediaTarget | Mapping[str, Any],
        *,
        content_b64: str | None = None,
        content: str | None = None,
        content_file: str | None = None,
        language: str | None = None,
        hi: bool | None = None,
        forced: bool | None = None,
        format: str | None = None,
        expected_file_version: str | None = None,
        create_backup: bool | None = None,
        history_note: str | None = None,
        output_mode: str | None = None,
        output_suffix: str | None = None,
    ) -> dict[str, Any]:
        return _payload(
            "write",
            target=dict(target),
            content_b64=content_b64,
            content=content,
            content_file=content_file,
            language=language,
            hi=hi,
            forced=forced,
            format=format,
            expected_file_version=expected_file_version,
            create_backup=create_backup,
            history_note=history_note,
            output_mode=output_mode,
            output_suffix=output_suffix,
        )

    async def write(
        self,
        target: MediaTarget | Mapping[str, Any],
        *,
        content_b64: str | None = None,
        content: str | None = None,
        content_file: str | None = None,
        language: str | None = None,
        hi: bool | None = None,
        forced: bool | None = None,
        format: str | None = None,
        expected_file_version: str | None = None,
        create_backup: bool | None = None,
        history_note: str | None = None,
        output_mode: str | None = None,
        output_suffix: str | None = None,
        timeout: float | None = None,
    ) -> WriteSubtitleResult:
        params = self._write_params(
            target,
            content_b64=content_b64,
            content=content,
            content_file=content_file,
            language=language,
            hi=hi,
            forced=forced,
            format=format,
            expected_file_version=expected_file_version,
            create_backup=create_backup,
            history_note=history_note,
            output_mode=output_mode,
            output_suffix=output_suffix,
        )
        return cast(
            WriteSubtitleResult, cast(object, await self._ctx.host_call(HOST_SUBTITLES, params, timeout=timeout))
        )

    def write_sync(
        self,
        target: MediaTarget | Mapping[str, Any],
        *,
        content_b64: str | None = None,
        content: str | None = None,
        content_file: str | None = None,
        language: str | None = None,
        hi: bool | None = None,
        forced: bool | None = None,
        format: str | None = None,
        expected_file_version: str | None = None,
        create_backup: bool | None = None,
        history_note: str | None = None,
        output_mode: str | None = None,
        output_suffix: str | None = None,
        timeout: float | None = None,
    ) -> WriteSubtitleResult:
        params = self._write_params(
            target,
            content_b64=content_b64,
            content=content,
            content_file=content_file,
            language=language,
            hi=hi,
            forced=forced,
            format=format,
            expected_file_version=expected_file_version,
            create_backup=create_backup,
            history_note=history_note,
            output_mode=output_mode,
            output_suffix=output_suffix,
        )
        return cast(
            WriteSubtitleResult, cast(object, self._ctx.host_call_sync(HOST_SUBTITLES, params, timeout=timeout))
        )

    async def transcribe(
        self,
        target: MediaTarget | Mapping[str, Any],
        *,
        target_language: str | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> TranscribeResult:
        body = _payload(
            "transcribe",
            target=dict(target),
            target_language=target_language,
            params=dict(params) if params is not None else None,
        )
        return cast(TranscribeResult, cast(object, await self._ctx.host_call(HOST_SUBTITLES, body, timeout=timeout)))

    def transcribe_sync(
        self,
        target: MediaTarget | Mapping[str, Any],
        *,
        target_language: str | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> TranscribeResult:
        body = _payload(
            "transcribe",
            target=dict(target),
            target_language=target_language,
            params=dict(params) if params is not None else None,
        )
        return cast(TranscribeResult, cast(object, self._ctx.host_call_sync(HOST_SUBTITLES, body, timeout=timeout)))

    async def translate(
        self,
        target: MediaTarget | Mapping[str, Any],
        target_language: str,
        *,
        content_b64: str | None = None,
        content: str | None = None,
        content_file: str | None = None,
        format: str | None = None,
        source_language: str | None = None,
        connection_id: int | str | None = None,
        timeout: float | None = None,
    ) -> TranslateResult:
        body = _payload(
            "translate",
            target=dict(target),
            target_language=target_language,
            content_b64=content_b64,
            content=content,
            content_file=content_file,
            format=format,
            source_language=source_language,
            connection_id=connection_id,
        )
        return cast(TranslateResult, cast(object, await self._ctx.host_call(HOST_SUBTITLES, body, timeout=timeout)))

    def translate_sync(
        self,
        target: MediaTarget | Mapping[str, Any],
        target_language: str,
        *,
        content_b64: str | None = None,
        content: str | None = None,
        content_file: str | None = None,
        format: str | None = None,
        source_language: str | None = None,
        connection_id: int | str | None = None,
        timeout: float | None = None,
    ) -> TranslateResult:
        body = _payload(
            "translate",
            target=dict(target),
            target_language=target_language,
            content_b64=content_b64,
            content=content,
            content_file=content_file,
            format=format,
            source_language=source_language,
            connection_id=connection_id,
        )
        return cast(TranslateResult, cast(object, self._ctx.host_call_sync(HOST_SUBTITLES, body, timeout=timeout)))

    async def run_tool(
        self,
        target: MediaTarget | Mapping[str, Any],
        tool: str,
        *,
        content_b64: str | None = None,
        content: str | None = None,
        content_file: str | None = None,
        format: str | None = None,
        language: str | None = None,
        hi: bool | None = None,
        forced: bool | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = _payload(
            "run_tool",
            target=dict(target),
            tool=tool,
            content_b64=content_b64,
            content=content,
            content_file=content_file,
            format=format,
            language=language,
            hi=hi,
            forced=forced,
            params=dict(params) if params is not None else None,
        )
        return await self._ctx.host_call(HOST_SUBTITLES, body, timeout=timeout)

    def run_tool_sync(
        self,
        target: MediaTarget | Mapping[str, Any],
        tool: str,
        *,
        content_b64: str | None = None,
        content: str | None = None,
        content_file: str | None = None,
        format: str | None = None,
        language: str | None = None,
        hi: bool | None = None,
        forced: bool | None = None,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = _payload(
            "run_tool",
            target=dict(target),
            tool=tool,
            content_b64=content_b64,
            content=content,
            content_file=content_file,
            format=format,
            language=language,
            hi=hi,
            forced=forced,
            params=dict(params) if params is not None else None,
        )
        return self._ctx.host_call_sync(HOST_SUBTITLES, body, timeout=timeout)

    async def search(
        self,
        target: MediaTarget | Mapping[str, Any],
        *,
        target_language: str | None = None,
        hi: bool | None = None,
        forced: bool | None = None,
        providers: Sequence[str] | None = None,
        min_score: int | float | None = None,
        timeout: float | None = None,
    ) -> SearchSubtitleResult:
        body = _payload(
            "search",
            target=dict(target),
            target_language=target_language,
            hi=hi,
            forced=forced,
            providers=list(providers) if providers is not None else None,
            min_score=min_score,
        )
        return cast(
            SearchSubtitleResult, cast(object, await self._ctx.host_call(HOST_SUBTITLES, body, timeout=timeout))
        )

    def search_sync(
        self,
        target: MediaTarget | Mapping[str, Any],
        *,
        target_language: str | None = None,
        hi: bool | None = None,
        forced: bool | None = None,
        providers: Sequence[str] | None = None,
        min_score: int | float | None = None,
        timeout: float | None = None,
    ) -> SearchSubtitleResult:
        body = _payload(
            "search",
            target=dict(target),
            target_language=target_language,
            hi=hi,
            forced=forced,
            providers=list(providers) if providers is not None else None,
            min_score=min_score,
        )
        return cast(SearchSubtitleResult, cast(object, self._ctx.host_call_sync(HOST_SUBTITLES, body, timeout=timeout)))


class AiTransformClient:
    """Sub-client for ``host.ai_transform.v1``."""

    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def list_connections(self, *, timeout: float | None = None) -> dict[str, Any]:
        return await self._ctx.host_call(HOST_AI_TRANSFORM, _payload("list_connections"), timeout=timeout)

    def list_connections_sync(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self._ctx.host_call_sync(HOST_AI_TRANSFORM, _payload("list_connections"), timeout=timeout)

    async def list_models(self, connection_id: int | str, *, timeout: float | None = None) -> dict[str, Any]:
        return await self._ctx.host_call(
            HOST_AI_TRANSFORM, _payload("list_models", connection_id=connection_id), timeout=timeout
        )

    def list_models_sync(self, connection_id: int | str, *, timeout: float | None = None) -> dict[str, Any]:
        return self._ctx.host_call_sync(
            HOST_AI_TRANSFORM, _payload("list_models", connection_id=connection_id), timeout=timeout
        )

    async def transform_lines(
        self,
        lines: Sequence[str],
        system_prompt: str,
        *,
        language: str | None = None,
        task_tag: str | None = None,
        connection_id: int | str | None = None,
        model_override: str | None = None,
        chunk_size: int | None = None,
        overlap_context: int | None = None,
        media: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> AiTransformResult:
        body = _payload(
            "transform_lines",
            lines=list(lines),
            system_prompt=system_prompt,
            language=language,
            task_tag=task_tag,
            connection_id=connection_id,
            model_override=model_override,
            chunk_size=chunk_size,
            overlap_context=overlap_context,
            media=dict(media) if media is not None else None,
        )
        return cast(
            AiTransformResult, cast(object, await self._ctx.host_call(HOST_AI_TRANSFORM, body, timeout=timeout))
        )

    def transform_lines_sync(
        self,
        lines: Sequence[str],
        system_prompt: str,
        *,
        language: str | None = None,
        task_tag: str | None = None,
        connection_id: int | str | None = None,
        model_override: str | None = None,
        chunk_size: int | None = None,
        overlap_context: int | None = None,
        media: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> AiTransformResult:
        body = _payload(
            "transform_lines",
            lines=list(lines),
            system_prompt=system_prompt,
            language=language,
            task_tag=task_tag,
            connection_id=connection_id,
            model_override=model_override,
            chunk_size=chunk_size,
            overlap_context=overlap_context,
            media=dict(media) if media is not None else None,
        )
        return cast(AiTransformResult, cast(object, self._ctx.host_call_sync(HOST_AI_TRANSFORM, body, timeout=timeout)))


class PluginsClient:
    """Sub-client for ``host.plugins.v1``."""

    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def catalog(self, *, timeout: float | None = None) -> PluginCatalog:
        return cast(
            PluginCatalog, cast(object, await self._ctx.host_call(HOST_PLUGINS, _payload("catalog"), timeout=timeout))
        )

    def catalog_sync(self, *, timeout: float | None = None) -> PluginCatalog:
        return cast(
            PluginCatalog, cast(object, self._ctx.host_call_sync(HOST_PLUGINS, _payload("catalog"), timeout=timeout))
        )

    async def list(
        self,
        *,
        kind: str | None = None,
        provides: str | None = None,
        timeout: float | None = None,
    ) -> PluginListResult:
        return cast(
            PluginListResult,
            cast(
                object,
                await self._ctx.host_call(
                    HOST_PLUGINS, _payload("list", kind=kind, provides=provides), timeout=timeout
                ),
            ),
        )

    def list_sync(
        self,
        *,
        kind: str | None = None,
        provides: str | None = None,
        timeout: float | None = None,
    ) -> PluginListResult:
        return cast(
            PluginListResult,
            cast(
                object,
                self._ctx.host_call_sync(HOST_PLUGINS, _payload("list", kind=kind, provides=provides), timeout=timeout),
            ),
        )

    async def call(
        self,
        plugin_id: str,
        target_op: str,
        request: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = _payload(
            "call",
            plugin_id=plugin_id,
            target_op=target_op,
            request=dict(request) if request is not None else None,
            timeout=timeout,
        )
        return await self._ctx.host_call(HOST_PLUGINS, body, timeout=timeout)

    def call_sync(
        self,
        plugin_id: str,
        target_op: str,
        request: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = _payload(
            "call",
            plugin_id=plugin_id,
            target_op=target_op,
            request=dict(request) if request is not None else None,
            timeout=timeout,
        )
        return self._ctx.host_call_sync(HOST_PLUGINS, body, timeout=timeout)


class JobsClient:
    """Sub-client for ``host.jobs.v1``."""

    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    async def enqueue(
        self,
        target_op: str = "run",
        request: Mapping[str, Any] | None = None,
        *,
        job_name: str | None = None,
        timeout: float | None = None,
    ) -> QueuedJobResult:
        body = _payload(
            "enqueue",
            target_op=target_op,
            request=dict(request) if request is not None else None,
            job_name=job_name,
        )
        return cast(QueuedJobResult, cast(object, await self._ctx.host_call(HOST_JOBS, body, timeout=timeout)))

    def enqueue_sync(
        self,
        target_op: str = "run",
        request: Mapping[str, Any] | None = None,
        *,
        job_name: str | None = None,
        timeout: float | None = None,
    ) -> QueuedJobResult:
        body = _payload(
            "enqueue",
            target_op=target_op,
            request=dict(request) if request is not None else None,
            job_name=job_name,
        )
        return cast(QueuedJobResult, cast(object, self._ctx.host_call_sync(HOST_JOBS, body, timeout=timeout)))

    async def status(self, job_id: int, *, timeout: float | None = None) -> JobStatusResult:
        return cast(
            JobStatusResult,
            cast(object, await self._ctx.host_call(HOST_JOBS, _payload("status", job_id=job_id), timeout=timeout)),
        )

    def status_sync(self, job_id: int, *, timeout: float | None = None) -> JobStatusResult:
        return cast(
            JobStatusResult,
            cast(object, self._ctx.host_call_sync(HOST_JOBS, _payload("status", job_id=job_id), timeout=timeout)),
        )


class EventsClient:
    """Sub-client for ``host.events.v1``."""

    def __init__(self, ctx: PluginContext) -> None:
        self._ctx = ctx

    @staticmethod
    def _emit_params(event: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        if not isinstance(event, str) or not event:
            raise ValueError("event must be a non-empty string")
        if payload is not None and not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        return {"op": "emit", "event": event, "payload": dict(payload) if payload is not None else {}}

    async def emit(
        self,
        event: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> EmitEventResult:
        """Emit a namespaced custom event; the host prefixes ``plugin.<plugin_id>.``."""
        return cast(
            EmitEventResult,
            cast(object, await self._ctx.host_call(HOST_EVENTS, self._emit_params(event, payload), timeout=timeout)),
        )

    def emit_sync(
        self,
        event: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> EmitEventResult:
        """Blocking form of :meth:`emit`."""
        return cast(
            EmitEventResult,
            cast(object, self._ctx.host_call_sync(HOST_EVENTS, self._emit_params(event, payload), timeout=timeout)),
        )


class HostClient:
    """Typed facade over ``ctx.host_call`` and ``ctx.host_call_sync`` for one request."""

    def __init__(self, ctx: PluginContext) -> None:
        self.media = MediaClient(ctx)
        self.subtitles = SubtitlesClient(ctx)
        self.ai_transform = AiTransformClient(ctx)
        self.plugins = PluginsClient(ctx)
        self.jobs = JobsClient(ctx)
        self.events = EventsClient(ctx)


__all__ = [
    "HOST_AI_TRANSFORM",
    "HOST_EVENTS",
    "HOST_JOBS",
    "HOST_MEDIA",
    "HOST_PLUGINS",
    "HOST_SUBTITLES",
    "AiTransformClient",
    "AiTransformResult",
    "Contributions",
    "EmitEventResult",
    "EventsClient",
    "HostClient",
    "JobStatusResult",
    "JobsClient",
    "MediaClient",
    "MediaItem",
    "MediaItemResult",
    "MediaListResult",
    "MediaTarget",
    "OptionSlotMetadata",
    "PluginAction",
    "PluginCatalog",
    "PluginEventSubscription",
    "PluginListResult",
    "PluginTask",
    "PluginTaskSchedule",
    "PluginWebhook",
    "PluginsClient",
    "ProgressData",
    "QueuedJobResult",
    "ReadSubtitleResult",
    "ResolveInstanceResult",
    "SearchContext",
    "SearchSubtitleResult",
    "SelectableOption",
    "SubtitleDescriptor",
    "SubtitleRef",
    "SubtitlesClient",
    "TranscribeResult",
    "TranslateResult",
    "ValidateResult",
    "WebhookRequest",
    "WebhookResponse",
    "WriteSubtitleResult",
]
