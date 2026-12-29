# coding=utf-8

"""Ask the sync engines how far off a subtitle is, without syncing it."""

from __future__ import annotations

import math
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from typing import Any

from app.config import settings
from app.jobs_queue import JobCancelled, jobs_queue
from subtitles.sync import _resolve_subsync_overrides
from subtitles.tools.subsync_engines import (
    DEFAULT_ENABLED_ENGINES,
    OUTPUT_MODE_OVERWRITE,
    SYNC_ENGINES,
    SyncEngineResult,
    normalize_enabled_engines,
)
from subtitles.tools.subsyncer import SubSyncer

MEASUREMENTS = (
    "offset_seconds",
    "framerate_scale_factor",
    "p90_offset_seconds",
    "quality_of_fit",
)


class UnknownEngineError(ValueError):
    """The caller asked for an engine that does not exist, or for none."""


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _measurement(engine: str, result: SyncEngineResult) -> dict[str, Any]:
    # The engine's own message is left out: it can name files on the server.
    raw = result.raw_result if isinstance(result.raw_result, Mapping) else {}
    return {
        "engine": engine,
        "status": result.status,
        "reason": result.reason,
        **{name: _number(raw.get(name)) for name in MEASUREMENTS},
    }


def _users_engines(arr_instance_id: int | None) -> list[str]:
    own = _resolve_subsync_overrides(arr_instance_id, False, None, None)[3]
    return normalize_enabled_engines(
        own
        if own is not None
        else getattr(settings.subsync, "enabled_engines", DEFAULT_ENABLED_ENGINES)
    )


def check_sync(
    video_path: str,
    subtitle_path: str,
    *,
    engines: Sequence[str] | None = None,
    language: str = "en",
    hi: bool = False,
    arr_instance_id: int | None = None,
    job_id: int | None = None,
    cancel: Any = None,
) -> list[dict[str, Any]]:
    """What each engine measures. ``engines`` defaults to the ones the user enabled.

    Each engine syncs a copy of its own in a temporary folder, so neither the subtitle nor another engine's
    measurement changes. The user's maximum offset does not apply: how far off the subtitle is, is the question.
    """
    if engines is None:
        engines = _users_engines(arr_instance_id)
    elif (
        not isinstance(engines, (list, tuple))
        or not engines
        or any(engine not in SYNC_ENGINES for engine in engines)
    ):
        raise UnknownEngineError(
            f"engines must be a list of: {', '.join(SYNC_ENGINES)}"
        )
    found = []
    with (
        jobs_queue.sync_execution_slot(job_id=job_id, cancel=cancel),
        tempfile.TemporaryDirectory(prefix="bazarr_sync_check_") as folder,
    ):
        copy = os.path.join(folder, f"copy{os.path.splitext(subtitle_path)[1]}")
        for engine in normalize_enabled_engines(engines):
            if cancel is not None and cancel.is_set():
                raise JobCancelled("The check was cancelled", job_id=job_id)
            shutil.copyfile(subtitle_path, copy)
            result = SubSyncer().sync(
                video_path=video_path,
                srt_path=copy,
                srt_lang=language,
                hi=hi,
                forced=False,
                max_offset_seconds=None,
                # Not forced on: searching for a frame rate makes ffsubsync misread subtitles that are fine.
                no_fix_framerate=settings.subsync.no_fix_framerate,
                gss=settings.subsync.gss,
                job_id=job_id,
                force_sync=True,
                output_mode=OUTPUT_MODE_OVERWRITE,
                enabled_engines=[engine],
                write_history=False,
                arr_instance_id=arr_instance_id,
                measure_only=True,
                cancel=cancel,
            )
            found.extend(_measurement(engine, item) for item in result.results)
    return found
