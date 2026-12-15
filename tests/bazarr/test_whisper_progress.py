# coding=utf-8
"""Tests for granular WhisperAI transcription progress streaming to Jobs Manager."""

from __future__ import annotations

import base64
import hashlib
import threading
from types import SimpleNamespace

import pytest
from subzero.language import Language

from app.jobs_queue import JobCancelled
from subtitles import whisper as whisper_mod
from subtitles import whisper_runtime


def _sample_srt_result(text: str = "Hello world") -> dict:
    raw = f"1\n00:00:00,000 --> 00:00:02,000\n{text}\n".encode("utf-8")
    return {
        "content_b64": base64.b64encode(raw).decode("ascii"),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
        "format": "srt",
        "encoding": "utf-8",
        "empty": False,
    }


def test_extract_progress_fraction_handles_all_wire_shapes_and_heartbeats():
    extract = whisper_mod._extract_progress_fraction

    # Standard bazarr_plugin_sdk PluginContext.progress wire payload
    assert extract(
        {
            "t": "progress",
            "id": 1,
            "fraction": 0.62,
            "message": "Transcribing segment 14/48 (62%)",
            "data": {"done": 620, "total": 1000},
        }
    ) == pytest.approx(0.62)

    # Fallback shapes: data.done/total, percent, progress, top-level done/total
    assert extract({"data": {"done": 14, "total": 48}}) == pytest.approx(14 / 48)
    assert extract({"percent": 75}) == pytest.approx(0.75)
    assert extract({"progress": 0.4}) == pytest.approx(0.4)
    assert extract({"progress": 40}) == pytest.approx(0.4)
    assert extract({"done": 3, "total": 4}) == pytest.approx(0.75)
    assert extract({"downloaded_bytes": 500, "total_bytes": 1000}) == pytest.approx(0.5)

    # Bare heartbeat and malformed payloads return None safely
    assert extract({"t": "progress", "id": 1}) is None
    assert extract({"fraction": True}) is None
    assert extract({"fraction": float("nan")}) is None
    assert extract({"fraction": float("inf")}) is None
    assert extract({"data": {"done": 5, "total": 0}}) is None
    assert extract("not-a-dict") is None


def test_make_whisper_job_progress_maps_all_stages_and_model_download_monotonically(
    monkeypatch,
):
    updates = []

    def _capture(**kw):
        updates.append(kw)
        return True

    monkeypatch.setattr(whisper_mod.jobs_queue, "update_job_progress", _capture)

    cb = whisper_mod._make_whisper_job_progress(42, "Demo Movie")
    assert cb is not None

    # Pre-transcription model download stays in [2, 12]
    cb(
        {
            "fraction": 0.5,
            "message": "Downloading Whisper model large-v3-turbo-q5_0 (50%)",
        }
    )
    cb({"fraction": 1.0, "message": "Model large-v3-turbo-q5_0 ready"})
    # Bare heartbeat should be ignored (no update emitted)
    cb({"t": "progress", "id": 1})
    # Stage 1: ffmpeg extraction
    cb({"fraction": 0.03, "message": "Extracting audio with ffmpeg"})
    cb({"fraction": 0.105, "message": "Extracting audio with ffmpeg (50%)"})
    cb({"fraction": 0.18, "message": "Audio extraction complete"})
    # Stage 2: Silero VAD
    cb({"fraction": 0.23, "message": "Running Silero VAD speech segmentation (50%)"})
    cb({"fraction": 0.28, "message": "Silero VAD detected 48 speech segments"})
    # Stage 3: Chunk / segment transcription
    cb({"fraction": 0.55, "message": "Transcribing segment 20/48 (42%)"})
    cb({"fraction": 0.95, "message": "Transcribing segment 48/48 (100%)"})
    # Message-only update preserves last value
    cb({"message": "Formatting SRT subtitles"})
    # Final plugin progress
    cb({"fraction": 1.0, "message": "Transcription complete"})

    assert len(updates) == 11
    values = [u["progress_value"] for u in updates]
    messages = [u["progress_message"] for u in updates]

    # Strictly non-decreasing across model download -> extraction -> VAD -> transcription
    assert values == sorted(values)
    assert all(u["progress_max"] == 100 for u in updates)
    assert updates[0]["progress_value"] == 7
    assert updates[1]["progress_value"] == 12
    # Extraction starts right after download band without getting stuck at 92%
    assert 12 <= updates[2]["progress_value"] < 30
    assert updates[-1]["progress_value"] == 92
    assert "Extracting audio with ffmpeg (50%)" in messages
    assert "Silero VAD detected 48 speech segments" in messages
    assert "Transcribing segment 20/48 (42%)" in messages
    assert "Formatting SRT subtitles" in messages


def test_make_whisper_job_progress_handles_older_coarse_plugin_and_cancellation(
    monkeypatch,
):
    updates = []

    def _capture(**kw):
        if len(updates) >= 2:
            raise JobCancelled("stopped", job_id=99)
        updates.append(kw)
        return True

    monkeypatch.setattr(whisper_mod.jobs_queue, "update_job_progress", _capture)
    cancelled_event = threading.Event()
    cb = whisper_mod._make_whisper_job_progress(
        99, "Episode", cancelled_event=cancelled_event
    )

    # Older v2.4.2 plugin emits coarse 1/4..4/4 progress
    cb({"data": {"done": 2, "total": 4}, "message": "Extracting audio with ffmpeg"})
    cb(
        {
            "data": {"done": 3, "total": 4},
            "message": "Transcribing locally with Whisper",
        }
    )
    # Third call hits JobCancelled; must NOT raise on reader thread, must set flag
    cb({"data": {"done": 4, "total": 4}, "message": "Transcription complete"})

    assert cancelled_event.is_set()
    assert updates[0]["progress_value"] == 47
    assert updates[1]["progress_value"] == 70


def test_queue_whisper_transcription_uses_percentage_scale(monkeypatch):
    queued = {}

    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(
        whisper_mod,
        "_resolve_whisper_queue_target",
        lambda *_a, **_kw: ("Demo Movie (2026)", 1, None),
    )

    def _fake_feed(**kw):
        queued.update(kw)
        return 123

    monkeypatch.setattr(whisper_mod.jobs_queue, "feed_jobs_pending_queue", _fake_feed)

    job_id, error = whisper_mod.queue_whisper_transcription(
        "movie", language="eng", radarr_id=7, translate=True
    )
    assert error is None
    assert job_id == 123
    assert queued["is_progress"] is True
    assert queued["progress_max"] == 100


def test_transcribe_item_with_whisper_streams_stages_and_translation_handoff(
    monkeypatch, tmp_path
):
    movie_file = tmp_path / "movie.mkv"
    movie_file.write_bytes(b"video")
    srt_file = tmp_path / "movie.en.srt"

    row = SimpleNamespace(
        id=1,
        arr_instance_id=1,
        radarrId=7,
        path=str(movie_file),
        sceneName="Movie.2026",
        audio_language="['English']",
        profileId=1,
        title="Demo Movie",
        year=2026,
    )
    updates = []

    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(whisper_mod, "_lookup_movie", lambda *_a, **_kw: (row, None))
    monkeypatch.setattr(
        whisper_mod,
        "get_audio_profile_languages",
        lambda *_a, **_kw: [{"name": "English", "code2": "en", "code3": "eng"}],
    )
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(whisper_mod.activity, "register", lambda *_a, **_kw: object())
    monkeypatch.setattr(
        whisper_mod,
        "get_audio_profile_languages",
        lambda *_a, **_kw: [{"name": "English", "code2": "en", "code3": "eng"}],
    )
    monkeypatch.setattr(
        whisper_mod.activity, "note_publication", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "update_job_progress",
        lambda **kw: updates.append(kw) or True,
    )
    monkeypatch.setattr(
        whisper_mod, "get_profiles_list", lambda **_kw: {"originalFormat": False}
    )
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *_a, **_kw: SimpleNamespace(original_path=path, name=path),
    )
    monkeypatch.setattr(whisper_runtime, "whisper_plugin_installed", lambda: True)

    def _fake_transcribe_video(
        video_path,
        target_lang,
        *,
        audio_languages=None,
        on_progress=None,
        cancel_check=None,
    ):
        del video_path, target_lang, audio_languages, cancel_check
        assert callable(on_progress)
        on_progress({"fraction": 0.10, "message": "Extracting audio with ffmpeg (47%)"})
        on_progress(
            {
                "fraction": 0.25,
                "message": "Running Silero VAD speech segmentation (70%)",
            }
        )
        on_progress({"fraction": 0.65, "message": "Transcribing segment 14/48 (62%)"})
        on_progress({"fraction": 1.0, "message": "Transcription complete"})
        return _sample_srt_result()

    monkeypatch.setattr(whisper_runtime, "transcribe_video", _fake_transcribe_video)
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda *_a: None)
    monkeypatch.setattr(whisper_mod, "publication_callback", lambda *_a, **_kw: None)

    class _NoopLock:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        whisper_mod, "subtitle_write_locks", lambda *_a, **_kw: _NoopLock()
    )

    def _fake_save(video, subtitle, *_a, **_kw):
        del video
        srt_file.write_bytes(subtitle.content)
        subtitle.storage_path = str(srt_file)
        return [subtitle]

    monkeypatch.setattr(whisper_mod, "_save_to_disk", _fake_save)
    monkeypatch.setattr(
        whisper_mod, "clear_mismatch_after_manual_save", lambda *_a: None
    )
    monkeypatch.setattr(
        whisper_mod,
        "process_subtitle",
        lambda **_kw: SimpleNamespace(
            path=str(movie_file),
            language_code="en",
            provider="whisperai",
            message="",
            score=100,
        ),
    )
    monkeypatch.setattr(whisper_mod, "history_log_movie", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        whisper_mod, "send_notifications_movie", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(whisper_mod, "store_subtitles_movie", lambda *_a, **_kw: None)
    monkeypatch.setattr(whisper_mod, "event_stream", lambda **_kw: None)

    result = whisper_mod.transcribe_item_with_whisper(
        "movie",
        language="eng",
        radarr_id=7,
        translate=True,
        job_id=501,
    )
    assert result.provider == "whisperai"

    messages = [u["progress_message"] for u in updates]
    numeric_values = [
        u["progress_value"] for u in updates if isinstance(u["progress_value"], int)
    ]

    assert numeric_values == sorted(numeric_values)
    assert any("Extracting audio with ffmpeg (47%)" in m for m in messages)
    assert any("Running Silero VAD speech segmentation (70%)" in m for m in messages)
    assert any("Transcribing segment 14/48 (62%)" in m for m in messages)
    assert any("Writing transcribed SRT subtitle" in m for m in messages)
    assert any("Post-processing transcribed subtitle" in m for m in messages)
    assert any(
        "Handing off transcribed subtitle for translation" in m for m in messages
    )
    assert updates[-1]["progress_value"] == "max"
    assert updates[-1]["progress_message"] == "WhisperAI transcription complete"


def test_transcribe_item_with_whisper_graceful_fallback_when_plugin_emits_no_progress(
    monkeypatch, tmp_path
):
    movie_file = tmp_path / "silent-worker.mkv"
    movie_file.write_bytes(b"video")
    srt_file = tmp_path / "silent-worker.en.srt"

    row = SimpleNamespace(
        id=2,
        arr_instance_id=1,
        radarrId=8,
        path=str(movie_file),
        sceneName="Silent.2026",
        audio_language="['English']",
        profileId=1,
        title="Silent Worker",
        year=2026,
    )
    updates = []

    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(whisper_mod, "_lookup_movie", lambda *_a, **_kw: (row, None))
    monkeypatch.setattr(
        whisper_mod,
        "get_audio_profile_languages",
        lambda *_a, **_kw: [{"name": "English", "code2": "en", "code3": "eng"}],
    )
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(whisper_mod.activity, "register", lambda *_a, **_kw: object())
    monkeypatch.setattr(
        whisper_mod,
        "get_audio_profile_languages",
        lambda *_a, **_kw: [{"name": "English", "code2": "en", "code3": "eng"}],
    )
    monkeypatch.setattr(
        whisper_mod.activity, "note_publication", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "update_job_progress",
        lambda **kw: updates.append(kw) or True,
    )
    monkeypatch.setattr(
        whisper_mod, "get_profiles_list", lambda **_kw: {"originalFormat": False}
    )
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *_a, **_kw: SimpleNamespace(original_path=path, name=path),
    )
    monkeypatch.setattr(whisper_runtime, "whisper_plugin_installed", lambda: True)
    # Older plugin that never invokes on_progress
    monkeypatch.setattr(
        whisper_runtime, "transcribe_video", lambda *_a, **_kw: _sample_srt_result()
    )
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda *_a: None)
    monkeypatch.setattr(whisper_mod, "publication_callback", lambda *_a, **_kw: None)

    class _NoopLock:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        whisper_mod, "subtitle_write_locks", lambda *_a, **_kw: _NoopLock()
    )

    def _fake_save(video, subtitle, *_a, **_kw):
        del video
        srt_file.write_bytes(subtitle.content)
        subtitle.storage_path = str(srt_file)
        return [subtitle]

    monkeypatch.setattr(whisper_mod, "_save_to_disk", _fake_save)
    monkeypatch.setattr(
        whisper_mod, "clear_mismatch_after_manual_save", lambda *_a: None
    )
    monkeypatch.setattr(
        whisper_mod,
        "process_subtitle",
        lambda **_kw: SimpleNamespace(
            path=str(movie_file),
            language_code="en",
            provider="whisperai",
            message="",
            score=100,
        ),
    )
    monkeypatch.setattr(whisper_mod, "history_log_movie", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        whisper_mod, "send_notifications_movie", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(whisper_mod, "store_subtitles_movie", lambda *_a, **_kw: None)
    monkeypatch.setattr(whisper_mod, "event_stream", lambda **_kw: None)

    whisper_mod.transcribe_item_with_whisper(
        "movie",
        language="eng",
        radarr_id=8,
        translate=False,
        job_id=502,
    )

    assert [u["progress_value"] for u in updates] == [2, 93, 96, "max"]
    assert updates[1]["progress_message"] == "Writing transcribed SRT subtitle"
    assert updates[2]["progress_message"] == "Post-processing transcribed subtitle"
    assert updates[3]["progress_message"] == "WhisperAI transcription complete"


def test_whisper_fallback_forwards_stage_text_without_clobbering_outer_job_counts(
    monkeypatch,
):
    updates = []

    monkeypatch.setattr(
        whisper_runtime, "whisper_availability", lambda: {"available": True}
    )
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "update_job_progress",
        lambda **kw: updates.append(kw) or True,
    )

    def _fake_transcribe_video(*_a, on_progress=None, **_kw):
        assert callable(on_progress)
        on_progress({"fraction": 0.5, "message": "Transcribing segment 10/20 (50%)"})
        return _sample_srt_result()

    monkeypatch.setattr(whisper_runtime, "transcribe_video", _fake_transcribe_video)

    video = SimpleNamespace(original_path="/media/ep.mkv", audio_languages=["eng"])
    cancel = SimpleNamespace(job_id=777, is_set=lambda: False)
    subs = whisper_mod.whisper_fallback_subtitle(video, Language("eng"), cancel=cancel)

    assert len(subs) == 1
    assert len(updates) == 1
    assert updates[0]["job_id"] == 777
    assert "Transcribing segment 10/20 (50%)" in updates[0]["progress_message"]
    assert "progress_value" not in updates[0]
    assert "progress_max" not in updates[0]


def test_cancellation_from_progress_callback_cancels_worker_and_preserves_job_id(
    monkeypatch,
):
    def _cancelled_update(**_kw):
        raise JobCancelled("stopped by user", job_id=888)

    monkeypatch.setattr(
        whisper_mod.jobs_queue, "update_job_progress", _cancelled_update
    )

    def _fake_transcribe_video(*_a, on_progress=None, cancel_check=None, **_kw):
        assert callable(on_progress)
        assert callable(cancel_check)
        on_progress({"fraction": 0.4, "message": "Transcribing segment 4/10 (40%)"})
        if cancel_check():
            raise whisper_runtime.WhisperRuntimeError(
                "cancelled", code="cancelled", status_code=499
            )
        return _sample_srt_result()

    monkeypatch.setattr(whisper_runtime, "transcribe_video", _fake_transcribe_video)

    progress_cancel = threading.Event()
    on_progress = whisper_mod._make_whisper_job_progress(
        888, "Show", cancelled_event=progress_cancel
    )
    cancel = whisper_mod._CombinedCancel(
        SimpleNamespace(job_id=888, is_set=lambda: False),
        progress_cancel,
    )
    video = SimpleNamespace(original_path="/media/show.mkv", audio_languages=["eng"])

    with pytest.raises(JobCancelled) as exc_info:
        whisper_mod.transcribe_via_plugin(
            video,
            Language("eng"),
            cancel=cancel,
            on_progress=on_progress,
        )
    assert exc_info.value.job_id == 888


def test_transcribe_source_streams_progress_and_stage_4(monkeypatch, tmp_path):
    video_file = tmp_path / "source-movie.mkv"
    video_file.write_bytes(b"video")
    srt_file = tmp_path / "source-movie.en.srt"

    fake_source = SimpleNamespace(
        item_id=10,
        source_id=1,
        path=str(video_file),
        media_type="movie",
        publication_type="movie",
        profile_id=1,
        audio_language="['English']",
        scene_name="None",
        kind="movie",
    )
    updates = []

    import media_sources.context as ms_ctx
    import media_sources.manual as ms_manual
    import subtitles.manual as sub_manual

    monkeypatch.setattr(ms_ctx, "resolve_item", lambda _id: fake_source)
    monkeypatch.setattr(ms_ctx, "source_item_title", lambda _src: "Source Movie")
    monkeypatch.setattr(ms_manual, "current_manual_source", lambda src: src)
    monkeypatch.setattr(whisper_mod.activity, "register", lambda *_a, **_kw: object())
    monkeypatch.setattr(
        whisper_mod,
        "get_audio_profile_languages",
        lambda *_a, **_kw: [{"name": "English", "code2": "en", "code3": "eng"}],
    )
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "update_job_progress",
        lambda **kw: updates.append(kw) or True,
    )
    monkeypatch.setattr(
        whisper_mod,
        "_prepare_source_whisper_video",
        lambda _src: (
            SimpleNamespace(original_path=str(video_file), name=str(video_file)),
            False,
        ),
    )
    monkeypatch.setattr(whisper_runtime, "whisper_plugin_installed", lambda: True)

    def _fake_transcribe_video(*_a, on_progress=None, **_kw):
        assert callable(on_progress)
        on_progress({"fraction": 0.15, "message": "Extracting audio with ffmpeg (80%)"})
        on_progress({"fraction": 0.60, "message": "Transcribing segment 12/20 (60%)"})
        return _sample_srt_result()

    monkeypatch.setattr(whisper_runtime, "transcribe_video", _fake_transcribe_video)
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda *_a: None)
    monkeypatch.setattr(whisper_mod, "publication_callback", lambda *_a, **_kw: None)

    class _NoopLock:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        whisper_mod, "subtitle_write_locks", lambda *_a, **_kw: _NoopLock()
    )

    def _fake_save(video, subtitle, *_a, **_kw):
        del video
        srt_file.write_bytes(subtitle.content)
        subtitle.storage_path = str(srt_file)
        return [subtitle]

    monkeypatch.setattr(sub_manual, "_save_downloaded_subtitles", _fake_save)
    monkeypatch.setattr(
        whisper_mod,
        "process_subtitle",
        lambda **_kw: SimpleNamespace(
            path=str(video_file),
            language_code="en",
            provider="whisperai",
            message="",
            score=100,
            source_indexed=True,
        ),
    )
    monkeypatch.setattr(
        whisper_mod,
        "_finalize_source_whisper",
        lambda *_a, job_id=None, **_kw: whisper_mod.jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value="max",
            progress_message="WhisperAI transcription complete",
            allow_cancelled=True,
        ),
    )

    whisper_mod._transcribe_source(
        item_id=10,
        target_language=Language("eng"),
        translate=True,
        job_id=601,
    )

    messages = [u["progress_message"] for u in updates]
    assert any("Extracting audio with ffmpeg (80%)" in m for m in messages)
    assert any("Transcribing segment 12/20 (60%)" in m for m in messages)
    assert any("Writing transcribed SRT subtitle" in m for m in messages)
    assert any("Post-processing transcribed subtitle" in m for m in messages)
    assert any(
        "Handing off transcribed subtitle for translation" in m for m in messages
    )
    assert updates[-1]["progress_value"] == "max"


def test_sdk_plugin_context_progress_wire_roundtrip_into_job_progress(monkeypatch):
    from provider_hub.sdk_dist.bazarr_plugin_sdk.context import PluginContext

    updates = []
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "update_job_progress",
        lambda **kw: updates.append(kw) or True,
    )
    on_progress = whisper_mod._make_whisper_job_progress(707, "Wire Test")

    class _FakeOp:
        def __init__(self):
            self.op = "transcribe"
            self.id = 1
            self.cancelled = threading.Event()
            self.secrets = {}

        def progress(self, fraction=None, message=None, data=None):
            frame = {"t": "progress", "id": self.id}
            if fraction is not None:
                frame["fraction"] = fraction
            if message is not None:
                frame["message"] = message
            if data is not None:
                frame["data"] = data
            on_progress(frame)

    ctx = PluginContext(
        _FakeOp(), kind_api="bazarr.transcriber.v1", heartbeat_interval=15.0
    )
    ctx.progress(100, 1000, "Extracting audio with ffmpeg (47%)")
    ctx.heartbeat()
    ctx._last_progress = 0.0
    ctx.progress(620, 1000, "Transcribing segment 14/48 (62%)")
    ctx.progress(1000, 1000, "Transcription complete")

    assert len(updates) == 3
    assert updates[0]["progress_message"] == "Extracting audio with ffmpeg (47%)"
    assert updates[1]["progress_message"] == "Transcribing segment 14/48 (62%)"
    assert updates[2]["progress_value"] == 92
    assert (
        updates[0]["progress_value"]
        < updates[1]["progress_value"]
        < updates[2]["progress_value"]
    )


def test_mid_flow_vad_or_model_download_does_not_peg_progress_at_92(monkeypatch):
    updates = []
    monkeypatch.setattr(
        whisper_mod.jobs_queue,
        "update_job_progress",
        lambda **kw: updates.append(kw) or True,
    )
    cb = whisper_mod._make_whisper_job_progress(808, "Mid-Flow VAD Movie")

    # Stage 1: ffmpeg extraction completes at 180/1000 -> 19%
    cb({"fraction": 0.03, "message": "Extracting audio with ffmpeg"})
    cb({"fraction": 0.18, "message": "Audio extraction complete"})
    # Mid-flow Silero VAD download inside transcribe() emits 1/2, 99%, and 2/2 ready
    cb({"fraction": 0.5, "message": "Downloading Silero VAD model"})
    cb({"fraction": 0.99, "message": "Downloading Silero VAD model (99%)"})
    cb({"fraction": 1.0, "message": "Silero VAD model ready"})
    # Stage 2 & 3 continue smoothly without being pegged at 92%
    cb({"fraction": 0.23, "message": "Running Silero VAD speech segmentation (50%)"})
    cb({"fraction": 0.45, "message": "Transcribing segment 1/4 (25%)"})
    cb({"fraction": 0.95, "message": "Transcribing segment 4/4 (100%)"})
    cb({"fraction": 1.0, "message": "Transcription complete"})

    values = [u["progress_value"] for u in updates]
    assert values == sorted(values)
    # Extraction end maps to 19; mid-flow download holds at 19 instead of jumping to 92
    assert updates[1]["progress_value"] == 19
    assert updates[2]["progress_value"] == 19
    assert updates[3]["progress_value"] == 19
    assert updates[4]["progress_value"] == 19
    assert updates[4]["progress_message"] == "Silero VAD model ready"
    # VAD and segments advance monotonically after download
    assert (
        19
        < updates[5]["progress_value"]
        < updates[6]["progress_value"]
        < updates[7]["progress_value"]
    )
    assert updates[-1]["progress_value"] == 92


def test_post_publication_cancel_still_commits_history_and_index(monkeypatch, tmp_path):
    from app.jobs_queue import JobCancelled

    movie_file = tmp_path / "Movie.mkv"
    movie_file.write_bytes(b"video")
    srt_file = tmp_path / "Movie.en.srt"

    row = SimpleNamespace(
        id=42,
        radarrId=77,
        arr_instance_id=1,
        title="Cancel Accounting Movie",
        path=str(movie_file),
        sceneName="None",
        profileId=None,
        audio_language="English",
    )
    cancelled = {"flag": False}
    history_calls = []
    store_calls = []

    def _update_progress(**kw):
        if cancelled["flag"] and not kw.get("allow_cancelled", False):
            raise JobCancelled("cancelled during post-processing")
        return True

    monkeypatch.setattr(whisper_mod, "ensure_whisper_available", lambda: None)
    monkeypatch.setattr(whisper_mod, "_lookup_movie", lambda *_a, **_kw: (row, None))
    monkeypatch.setattr(
        whisper_mod,
        "get_audio_profile_languages",
        lambda *_a, **_kw: [{"name": "English", "code2": "en", "code3": "eng"}],
    )
    monkeypatch.setattr(
        whisper_mod.path_mappings, "path_replace_instance", lambda p, *_a: p
    )
    monkeypatch.setattr(whisper_mod.activity, "register", lambda *_a, **_kw: object())
    monkeypatch.setattr(
        whisper_mod.activity, "note_publication", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(whisper_mod.jobs_queue, "update_job_progress", _update_progress)
    monkeypatch.setattr(
        whisper_mod, "get_profiles_list", lambda **_kw: {"originalFormat": False}
    )
    monkeypatch.setattr(
        whisper_mod,
        "get_video",
        lambda path, *_a, **_kw: SimpleNamespace(original_path=path, name=path),
    )
    monkeypatch.setattr(whisper_runtime, "whisper_plugin_installed", lambda: True)
    monkeypatch.setattr(
        whisper_runtime, "transcribe_video", lambda *_a, **_kw: _sample_srt_result()
    )
    monkeypatch.setattr(whisper_mod, "get_subzero_mods", lambda *_a: None)
    monkeypatch.setattr(whisper_mod, "publication_callback", lambda *_a, **_kw: None)

    class _NoopLock:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        whisper_mod, "subtitle_write_locks", lambda *_a, **_kw: _NoopLock()
    )

    def _fake_save(video, subtitle, *_a, **_kw):
        del video
        srt_file.write_bytes(subtitle.content)
        subtitle.storage_path = str(srt_file)
        return [subtitle]

    def _fake_process(**_kw):
        # Simulate user cancelling while post-processing / translation queueing ran
        cancelled["flag"] = True
        return SimpleNamespace(
            path=str(movie_file),
            language_code="en",
            provider="whisperai",
            message="",
            score=100,
        )

    monkeypatch.setattr(whisper_mod, "_save_to_disk", _fake_save)
    monkeypatch.setattr(
        whisper_mod, "clear_mismatch_after_manual_save", lambda *_a: None
    )
    monkeypatch.setattr(whisper_mod, "process_subtitle", _fake_process)
    monkeypatch.setattr(
        whisper_mod,
        "history_log_movie",
        lambda *a, **kw: history_calls.append((a, kw)),
    )
    monkeypatch.setattr(
        whisper_mod, "send_notifications_movie", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        whisper_mod,
        "store_subtitles_movie",
        lambda *a, **kw: store_calls.append((a, kw)),
    )
    monkeypatch.setattr(whisper_mod, "event_stream", lambda **_kw: None)

    result = whisper_mod.transcribe_item_with_whisper(
        media_type="movie",
        radarr_id=77,
        language="eng",
        translate=True,
        job_id=909,
    )

    assert result is not None
    assert len(history_calls) == 1
    assert len(store_calls) == 1
