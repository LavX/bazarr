# coding=utf-8

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import stat
import sys
import textwrap
import time
from threading import Event, Thread, Timer
from types import SimpleNamespace

from flask import Flask
from flask_restx import Api
import pytest

import app.database  # noqa: F401
from subtitles import sync as sync_module
from subtitles.tools import lapse as lapse_module
from subtitles.tools import subsyncer as subsyncer_module
from subtitles.tools.lapse import (
    check_lapse,
    lapse_availability,
    run_lapse,
    validate_lapse_url,
)
from subtitles.tools.subsync_engines import (
    DEFAULT_ENABLED_ENGINES,
    ENGINE_LABELS,
    InMemorySubsyncFailureStore,
    OUTPUT_MODE_KEEP_ALL,
    OUTPUT_MODE_OVERWRITE,
    REASON_ENGINE_DECLINED,
    REASON_ENGINE_FAILED,
    REASON_ENGINE_UNAVAILABLE,
    REASON_MISSING_ENGINE,
    REASON_RESULT_REJECTED,
    RESULT_SKIPPED,
    SYNC_ENGINES,
    SubsyncEngineRunner,
    engine_output_path,
    is_sync_engine_language_key,
    is_sync_engine_output,
    normalize_enabled_engines,
    sync_engine_from_output_path,
)
from subtitles.tools.subsyncer import SubSyncer

SOLID = {
    "mode": "auto/shifted",
    "offset_ms": -4200,
    "ratio": 1.0,
    "sigma": 17.4,
    "verdict": "solid",
    "parts": 1,
    "written": True,
}


def _fake_lapse(tmp_path, returncode=0, result=None, body=""):
    exe = tmp_path / "lapse"
    exe.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            f"""
            import json, sys
            args = sys.argv[1:]
            with open({str(tmp_path / "args.json")!r}, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(args))
            result = {result!r}
            if result and result.get("written") and not result.get("unchanged"):
                with open(args[args.index("--output") + 1], "w", encoding="utf-8") as out:
                    out.write("synced")
            """
        )
        + textwrap.dedent(body)
        + textwrap.dedent(
            f"""
            if result is not None:
                print(json.dumps(result))
            sys.exit({returncode})
            """
        ),
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


@pytest.fixture
def subtitle(tmp_path):
    video = tmp_path / "Movie.mkv"
    video.write_text("", encoding="utf-8")
    srt = tmp_path / "Movie.en.srt"
    srt.write_text("original", encoding="utf-8")
    return srt


@pytest.fixture
def in_memory_runner(monkeypatch):
    store = InMemorySubsyncFailureStore()
    monkeypatch.setattr(
        subsyncer_module,
        "SubsyncEngineRunner",
        lambda: SubsyncEngineRunner(store),
    )
    monkeypatch.setattr(lapse_module.settings.subsync, "lapse_url", "")
    monkeypatch.setattr(lapse_module.settings.subsync, "lapse_path", "")
    return store


@pytest.fixture
def movie_history(monkeypatch):
    calls = []
    monkeypatch.setattr(
        subsyncer_module, "history_log_movie", lambda **kwargs: calls.append(kwargs)
    )
    monkeypatch.setattr(
        subsyncer_module, "language_from_alpha2", lambda code: "English"
    )
    monkeypatch.setattr(
        subsyncer_module,
        "path_mappings",
        SimpleNamespace(path_replace_reverse_instance=lambda path, _id, _kind: path),
    )
    return calls


def _sync(
    subtitle,
    *,
    enabled_engines=None,
    output_mode=OUTPUT_MODE_OVERWRITE,
    max_offset_seconds="60",
    write_history=True,
    **kwargs,
):
    syncer = SubSyncer()
    result = syncer.sync(
        video_path=str(subtitle.parent / "Movie.mkv"),
        srt_path=str(subtitle),
        srt_lang="en",
        hi=False,
        forced=False,
        max_offset_seconds=max_offset_seconds,
        no_fix_framerate=False,
        gss=False,
        radarr_id=1,
        output_mode=output_mode,
        enabled_engines=enabled_engines if enabled_engines is not None else ["lapse"],
        write_history=write_history,
        **kwargs,
    )
    return syncer, result


def _recorded_args(tmp_path):
    return json.loads((tmp_path / "args.json").read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------
# Registration, ordering, naming, language tags, combine exclusion, CPU features
# ------------------------------------------------------------------------------


def test_lapse_is_registered_as_fourth_sync_engine():
    assert SYNC_ENGINES == ("ffsubsync", "autosubsync", "alass", "lapse")
    assert DEFAULT_ENABLED_ENGINES == ["ffsubsync", "autosubsync", "alass"]
    assert ENGINE_LABELS["lapse"] == "LAPSE"
    assert (
        str(engine_output_path("/media/Movie.en.srt", "lapse"))
        == "/media/Movie.en.lapse.srt"
    )
    assert sync_engine_from_output_path("/media/Movie.en.lapse.srt") == "lapse"
    assert is_sync_engine_output("/media/Movie.en.lapse.srt") is True
    assert is_sync_engine_language_key("en:sync-lapse") is True
    assert is_sync_engine_language_key("en:hi:sync-lapse") is True


def test_normalize_enabled_engines_preserves_user_order_and_deduplicates():
    assert normalize_enabled_engines(None) == ["ffsubsync", "autosubsync", "alass"]
    assert normalize_enabled_engines(["lapse", "ffsubsync", "alass"]) == [
        "lapse",
        "ffsubsync",
        "alass",
    ]
    assert normalize_enabled_engines("lapse, ffsubsync, unknown, lapse, alass") == [
        "lapse",
        "ffsubsync",
        "alass",
    ]
    assert normalize_enabled_engines([]) == []


def test_content_api_and_combine_rules_recognize_lapse_outputs(tmp_path):
    from api.subtitles.content import _is_valid_language_code
    from subtitles.tools.combine.rules import _extract_code_and_priority

    assert _is_valid_language_code("en:sync-lapse") is True
    assert _is_valid_language_code("pt-BR:hi:sync-lapse") is True
    assert (
        _extract_code_and_priority("Movie", str(tmp_path / "Movie.en.lapse.srt"))
        is None
    )


def test_lapse_remains_usable_on_cpus_without_numpy_flags(monkeypatch):
    from utilities import cpu_features

    monkeypatch.setattr(
        cpu_features, "numpy_cpu_missing_flags", lambda: ["sse4_2", "popcnt"]
    )
    assert cpu_features.usable_sync_engines(
        ["ffsubsync", "lapse", "autosubsync", "alass"]
    ) == [
        "lapse",
        "alass",
    ]


# ------------------------------------------------------------------------------
# URL validation, availability status, and version checks
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("http://lapse:8080/", "http://lapse:8080"),
        ("https://lapse.internal:8443/prefix/", "https://lapse.internal:8443/prefix"),
    ],
)
def test_validate_lapse_url_accepts_http_and_https(raw, expected):
    assert validate_lapse_url(raw) == expected


@pytest.mark.parametrize("bad_url", ["", "ftp://lapse:8080", "lapse:8080", "http://"])
def test_validate_lapse_url_rejects_invalid_urls(bad_url):
    with pytest.raises(ValueError, match="Invalid LAPSE URL"):
        validate_lapse_url(bad_url)


def test_lapse_availability_reports_remote_local_and_missing(tmp_path, monkeypatch):
    exe = tmp_path / "lapse"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)

    remote = lapse_availability(url="http://lapse:8080/", path="")
    assert remote == {
        "available": True,
        "mode": "remote",
        "target": "http://lapse:8080",
        "reason": "",
    }

    bad_remote = lapse_availability(url="ftp://lapse:8080", path="")
    assert bad_remote["available"] is False
    assert bad_remote["mode"] == "remote"

    local = lapse_availability(url="", path=str(exe))
    assert local == {
        "available": True,
        "mode": "local",
        "target": str(exe),
        "reason": "",
    }

    missing = lapse_availability(url="", path=str(tmp_path / "missing"))
    assert missing["available"] is False
    assert missing["mode"] == "unconfigured"
    assert "not found" in missing["reason"]


# ------------------------------------------------------------------------------
# Local LAPSE execution via SubSyncer & multi-engine fallback
# ------------------------------------------------------------------------------


def test_local_solid_result_overwrites_subtitle_and_logs_history(
    tmp_path, monkeypatch, subtitle, in_memory_runner, movie_history
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, {**SOLID, "parts": 2}),
    )

    _syncer, result = _sync(subtitle)

    assert result.success is True
    assert [item.engine for item in result.successful_results] == ["lapse"]
    assert subtitle.read_text(encoding="utf-8") == "synced"
    recorded = _recorded_args(tmp_path)
    assert recorded[:2] == [str(tmp_path / "Movie.mkv"), str(subtitle)]
    assert "--no-backup" in recorded
    assert "--no-sidecar" in recorded
    assert "--json" in recorded
    assert movie_history[0]["result"].message == (
        "English subtitles synchronization using lapse (overwrite) ended with an offset of "
        "-4.2 seconds and a framerate scale factor of 1.00. "
        "The subtitles were split in 2 parts."
    )


def test_local_keep_all_creates_lapse_sidecar_output(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, SOLID),
    )

    _syncer, result = _sync(
        subtitle,
        enabled_engines=["lapse"],
        output_mode=OUTPUT_MODE_KEEP_ALL,
        write_history=False,
    )

    assert result.success is True
    assert subtitle.read_text(encoding="utf-8") == "original"
    sidecar = tmp_path / "Movie.en.lapse.srt"
    assert sidecar.read_text(encoding="utf-8") == "synced"


def test_unreadable_solid_result_leaves_subtitles_untouched(
    tmp_path, monkeypatch, subtitle, in_memory_runner, movie_history
):
    bad_result = {key: value for key, value in SOLID.items() if key != "ratio"}
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, bad_result),
    )

    _syncer, result = _sync(subtitle)

    assert result.success is False
    assert result.results[0].reason == REASON_ENGINE_FAILED
    assert "ratio" in result.results[0].message
    assert subtitle.read_text(encoding="utf-8") == "original"
    assert movie_history == []


@pytest.mark.parametrize(
    "reference,force_audio,original_stream,force_sync,expected_tail",
    [
        ("a:1", False, None, False, ["--no-embedded", "--audio-track", "1"]),
        ("s:2", False, None, False, ["--sub-track", "2"]),
        ("a:0", False, None, False, ["--no-embedded", "--audio-track", "0"]),
        ("s:0", False, None, False, ["--sub-track", "0"]),
        (None, True, None, False, ["--no-embedded"]),
        (None, True, None, True, ["--json"]),
        (None, True, "a:1", False, ["--no-embedded", "--audio-track", "1"]),
        (None, False, "a:2", True, ["--no-embedded", "--audio-track", "2"]),
    ],
)
def test_tracks_and_reference_flags_passed_to_lapse(
    tmp_path,
    monkeypatch,
    subtitle,
    in_memory_runner,
    reference,
    force_audio,
    original_stream,
    force_sync,
    expected_tail,
):
    monkeypatch.setattr(
        lapse_module.settings.subsync, "lapse_path", _fake_lapse(tmp_path, 0, SOLID)
    )
    monkeypatch.setattr(subsyncer_module.settings.subsync, "force_audio", force_audio)
    monkeypatch.setattr(
        subsyncer_module.settings.subsync,
        "use_original_language",
        bool(original_stream),
    )
    monkeypatch.setattr(
        subsyncer_module.settings.subsync, "auto_use_original_language", False
    )
    monkeypatch.setattr(
        SubSyncer,
        "_audio_stream_for_original_language",
        classmethod(lambda cls, **kwargs: original_stream),
    )

    _syncer, result = _sync(
        subtitle, reference=reference, force_sync=force_sync, write_history=False
    )

    assert result.success is True
    assert _recorded_args(tmp_path)[-len(expected_tail) :] == expected_tail


def test_external_subtitle_file_reference_replaces_video_argument(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync, "lapse_path", _fake_lapse(tmp_path, 0, SOLID)
    )
    reference = tmp_path / "Movie.da.srt"
    reference.write_text("reference", encoding="utf-8")

    _syncer, result = _sync(subtitle, reference=str(reference), write_history=False)

    assert result.success is True
    assert _recorded_args(tmp_path)[:2] == [str(reference), str(subtitle)]


@pytest.mark.parametrize(
    "returncode,result_payload,expected_reason,logged",
    [
        (
            3,
            {**SOLID, "verdict": "unsure", "written": False, "why": "not sure"},
            REASON_ENGINE_DECLINED,
            "unsure: not sure",
        ),
        (
            2,
            {**SOLID, "verdict": "nothing", "written": False, "why": "only 3 cues"},
            REASON_ENGINE_DECLINED,
            "nothing: only 3 cues",
        ),
        (
            0,
            {**SOLID, "offset_ms": 0, "unchanged": True},
            REASON_ENGINE_DECLINED,
            "nothing to change",
        ),
        (1, None, REASON_ENGINE_FAILED, "boom"),
    ],
)
def test_declined_and_failed_local_runs_fall_back_to_next_engine(
    tmp_path,
    monkeypatch,
    subtitle,
    in_memory_runner,
    returncode,
    result_payload,
    expected_reason,
    logged,
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(
            tmp_path, returncode, result_payload, "print('boom', file=sys.stderr)\n"
        ),
    )
    fallback_calls = []

    def fake_external(self, engine, output_path, video_path, no_fix_framerate):
        fallback_calls.append(engine)
        output_path.write_text(f"{engine} fallback", encoding="utf-8")
        return {"returncode": 0}

    monkeypatch.setattr(SubSyncer, "_run_external_engine", fake_external)

    _syncer, result = _sync(
        subtitle,
        enabled_engines=["lapse", "alass"],
        write_history=False,
    )

    assert result.success is True
    assert result.results[0].engine == "lapse"
    assert result.results[0].reason == expected_reason
    assert logged in result.results[0].message
    assert fallback_calls == ["alass"]
    assert subtitle.read_text(encoding="utf-8") == "alass fallback"
    expected_strikes = 0 if expected_reason == REASON_ENGINE_DECLINED else 1
    assert in_memory_runner.failure_count(str(subtitle), "lapse") == expected_strikes


def test_max_offset_seconds_rejects_excessive_lapse_shift_and_falls_back(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, {**SOLID, "offset_ms": 180000}),
    )

    def fake_external(self, engine, output_path, video_path, no_fix_framerate):
        output_path.write_text("alass fallback", encoding="utf-8")
        return {"returncode": 0}

    monkeypatch.setattr(SubSyncer, "_run_external_engine", fake_external)

    _syncer, result = _sync(
        subtitle,
        enabled_engines=["lapse", "alass"],
        max_offset_seconds="60",
        write_history=False,
    )

    assert result.success is True
    assert result.results[0].engine == "lapse"
    assert result.results[0].reason == REASON_RESULT_REJECTED
    assert "180.000 seconds" in result.results[0].message
    assert result.results[1].engine == "alass"
    assert subtitle.read_text(encoding="utf-8") == "alass fallback"


@pytest.mark.parametrize("name", ["missing", "not-executable"])
def test_missing_local_executable_skips_without_strike_and_falls_back(
    tmp_path, monkeypatch, subtitle, in_memory_runner, name
):
    (tmp_path / "not-executable").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        lapse_module.settings.subsync, "lapse_path", str(tmp_path / name)
    )

    def fake_external(self, engine, output_path, video_path, no_fix_framerate):
        output_path.write_text("alass fallback", encoding="utf-8")
        return {"returncode": 0}

    monkeypatch.setattr(SubSyncer, "_run_external_engine", fake_external)

    _syncer, result = _sync(
        subtitle,
        enabled_engines=["lapse", "alass"],
        write_history=False,
    )

    assert result.success is True
    assert result.results[0].engine == "lapse"
    assert result.results[0].status == RESULT_SKIPPED
    assert result.results[0].reason == REASON_MISSING_ENGINE
    assert in_memory_runner.failure_count(str(subtitle), "lapse") == 0
    assert subtitle.read_text(encoding="utf-8") == "alass fallback"


@pytest.mark.parametrize(
    "user_cache,expected",
    [
        (None, lambda tmp_path: str(tmp_path / "config" / "cache" / "lapse")),
        ("/elsewhere", lambda _tmp_path: "/elsewhere"),
    ],
)
def test_cache_directory_defaults_to_config_dir_unless_overridden(
    tmp_path, monkeypatch, subtitle, in_memory_runner, user_cache, expected
):
    monkeypatch.setattr(lapse_module.args, "config_dir", str(tmp_path / "config"))
    if user_cache:
        monkeypatch.setenv("LAPSE_CACHE", user_cache)
    else:
        monkeypatch.delenv("LAPSE_CACHE", raising=False)
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(
            tmp_path,
            0,
            SOLID,
            f"import os\nassert os.environ['LAPSE_CACHE'] == {expected(tmp_path)!r}\n",
        ),
    )

    _syncer, result = _sync(subtitle, write_history=False)

    assert result.success is True
    assert subtitle.read_text(encoding="utf-8") == "synced"


def test_local_stderr_progress_reports_through_subsyncer_callback(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(
            tmp_path,
            0,
            SOLID,
            "import os\n"
            "assert os.environ['LAPSE_PROGRESS'] == '1'\n"
            "print('Listening to the audio 40%', file=sys.stderr)\n",
        ),
    )
    progress_events = []

    _syncer, result = _sync(
        subtitle,
        write_history=False,
        progress_callback=lambda msg, val, total: progress_events.append(
            (msg, val, total)
        ),
    )

    assert result.success is True
    assert (
        "Running LAPSE (1/1): Listening to the audio (40%)",
        0,
        1,
    ) in progress_events


def test_timeout_terminates_local_lapse_process(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, SOLID, "import time\ntime.sleep(60)\n"),
    )
    monkeypatch.setattr(lapse_module, "LAPSE_TIMEOUT", 0.1)

    started = time.monotonic()
    _syncer, result = _sync(subtitle, write_history=False)

    assert time.monotonic() - started < 10
    assert result.success is False
    assert result.results[0].reason == REASON_ENGINE_FAILED
    assert "did not finish" in result.results[0].message
    assert subtitle.read_text(encoding="utf-8") == "original"


def _cancel_in(monkeypatch, delay=0.25):
    cancel_event = Event()
    job = SimpleNamespace(cancel_event=cancel_event, cancelled=False)
    monkeypatch.setattr(
        lapse_module.jobs_queue,
        "get_job",
        lambda job_id: job if job_id == 7 else None,
    )
    timer = Timer(delay, cancel_event.set)
    timer.start()
    return timer


def test_cancelled_job_terminates_local_lapse_without_failure_strike(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, SOLID, "import time\ntime.sleep(60)\n"),
    )
    timer = _cancel_in(monkeypatch, 0.25)
    try:
        started = time.monotonic()
        with pytest.raises(lapse_module.JobCancelled):
            _sync(subtitle, job_id=7, write_history=False)
    finally:
        timer.cancel()

    assert time.monotonic() - started < 10
    assert subtitle.read_text(encoding="utf-8") == "original"
    assert in_memory_runner.failure_count(str(subtitle), "lapse") == 0


def test_preflight_cancelled_job_never_spawns_local_lapse(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, SOLID),
    )
    cancel_event = Event()
    cancel_event.set()
    job = SimpleNamespace(cancel_event=cancel_event, cancelled=True)
    monkeypatch.setattr(lapse_module.jobs_queue, "get_job", lambda job_id: job)

    with pytest.raises(lapse_module.JobCancelled):
        _sync(subtitle, job_id=7, write_history=False)

    assert not (tmp_path / "args.json").exists()
    assert subtitle.read_text(encoding="utf-8") == "original"


# ------------------------------------------------------------------------------
# Remote LAPSE HTTP container mode
# ------------------------------------------------------------------------------


class FakeLapseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._reply(200, {"version": "2.5.1"})

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        self.server.posted.append(json.loads(self.rfile.read(length)))
        if self.server.status != 200:
            self._reply(self.server.status, {"error": "nope"})
            return
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            for line in self.server.lines:
                self._chunk(json.dumps(line).encode("utf-8") + b"\n")
            while self.server.heartbeat:
                self._chunk(b"\n")
                time.sleep(0.1)
            self._chunk(b"")
        except OSError:
            self.server.hung_up.set()

    def _chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def _reply(self, status, body):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def lapse_server(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLapseHandler)
    server.handle_error = lambda *args: None
    server.daemon_threads = True
    server.posted, server.lines, server.status = [], [], 200
    server.heartbeat, server.hung_up = False, Event()
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_url",
        f"http://127.0.0.1:{server.server_port}/",
    )
    yield server
    server.shutdown()
    server.server_close()


def _done(result=SOLID, subtitle="synced"):
    encoded = (
        base64.b64encode(subtitle.encode("utf-8")).decode("ascii")
        if subtitle is not None
        else None
    )
    return {"done": result, "subtitle": encoded}


def test_remote_solid_result_prefers_url_and_reports_progress(
    tmp_path, monkeypatch, subtitle, in_memory_runner, movie_history, lapse_server
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, SOLID),
    )
    lapse_server.lines = [{"progress": 40, "phase": "Listening to the audio"}, _done()]
    progress_events = []

    _syncer, result = _sync(
        subtitle,
        job_id=7,
        progress_callback=lambda msg, val, total: progress_events.append(
            (msg, val, total)
        ),
    )

    assert result.success is True
    assert subtitle.read_text(encoding="utf-8") == "synced"
    assert not (tmp_path / "args.json").exists()
    assert lapse_server.posted == [
        {
            "video": str(tmp_path / "Movie.mkv"),
            "subtitle": base64.b64encode(b"original").decode("ascii"),
            "filename": "Movie.en.srt",
            "reference": None,
            "reference_filename": None,
            "no_embedded": False,
            "audio_track": None,
            "sub_track": None,
        }
    ]
    assert (
        "Running LAPSE (1/1): Listening to the audio (40%)",
        0,
        1,
    ) in progress_events
    assert movie_history[0]["result"].message.startswith(
        "English subtitles synchronization using lapse (overwrite) ended with an offset of -4.2"
    )


def test_remote_sends_tracks_and_reference_subtitle(
    tmp_path, subtitle, in_memory_runner, lapse_server
):
    lapse_server.lines = [_done()]
    reference = tmp_path / "Movie.da.srt"
    reference.write_text("reference", encoding="utf-8")

    _sync(subtitle, reference="a:1", write_history=False)
    _sync(subtitle, reference=str(reference), write_history=False)

    assert (
        lapse_server.posted[0]["audio_track"],
        lapse_server.posted[0]["no_embedded"],
    ) == (
        1,
        True,
    )
    assert lapse_server.posted[1]["video"] is None
    assert lapse_server.posted[1]["reference"] == base64.b64encode(b"reference").decode(
        "ascii"
    )
    assert lapse_server.posted[1]["reference_filename"] == "Movie.da.srt"


def test_remote_unsure_verdict_is_never_written_and_declines(
    subtitle, in_memory_runner, movie_history, lapse_server
):
    lapse_server.lines = [
        _done({**SOLID, "verdict": "unsure", "why": "not sure"}, "synced")
    ]

    _syncer, result = _sync(subtitle)

    assert result.success is False
    assert result.results[0].reason == REASON_ENGINE_DECLINED
    assert "unsure: not sure" in result.results[0].message
    assert subtitle.read_text(encoding="utf-8") == "original"
    assert movie_history == []


@pytest.mark.parametrize(
    "status,lines,expected_text",
    [
        (404, [], "same path as in Bazarr"),
        (400, [], "nope"),
        (
            200,
            [{"error": "audio track 9 does not exist"}],
            "audio track 9 does not exist",
        ),
        (
            200,
            [{"progress": 10, "phase": "Listening"}],
            "closed before it sent a result",
        ),
    ],
)
def test_remote_errors_record_failure_and_keep_original(
    subtitle, in_memory_runner, lapse_server, status, lines, expected_text
):
    lapse_server.status, lapse_server.lines = status, lines

    _syncer, result = _sync(subtitle, write_history=False)

    assert result.success is False
    assert result.results[0].reason == REASON_ENGINE_FAILED
    assert expected_text in result.results[0].message
    assert subtitle.read_text(encoding="utf-8") == "original"


def test_unreachable_remote_service_raises_unavailable_and_falls_back(
    monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync, "lapse_url", "http://127.0.0.1:1"
    )

    def fake_external(self, engine, output_path, video_path, no_fix_framerate):
        output_path.write_text("alass fallback", encoding="utf-8")
        return {"returncode": 0}

    monkeypatch.setattr(SubSyncer, "_run_external_engine", fake_external)

    _syncer, result = _sync(
        subtitle,
        enabled_engines=["lapse", "alass"],
        write_history=False,
    )

    assert result.success is True
    assert result.results[0].engine == "lapse"
    assert result.results[0].status == RESULT_SKIPPED
    assert result.results[0].reason == REASON_ENGINE_UNAVAILABLE
    assert in_memory_runner.failure_count(str(subtitle), "lapse") == 0
    assert subtitle.read_text(encoding="utf-8") == "alass fallback"

    # Also verify user-facing outcome sentence in subtitles.sync
    sentence = sync_module._engine_outcome_sentence(result.results[0])
    assert sentence.startswith("LAPSE is unavailable:")


def test_cancelled_job_hangs_up_on_remote_server(
    monkeypatch, subtitle, in_memory_runner, lapse_server
):
    lapse_server.heartbeat = True
    timer = _cancel_in(monkeypatch, 0.25)
    try:
        with pytest.raises(lapse_module.JobCancelled):
            _sync(subtitle, job_id=7, write_history=False)
    finally:
        timer.cancel()

    assert lapse_server.hung_up.wait(3)
    assert subtitle.read_text(encoding="utf-8") == "original"


# ------------------------------------------------------------------------------
# check_lapse + POST /api/system/lapse/test + concurrent slot integration
# ------------------------------------------------------------------------------


def test_check_lapse_reads_remote_and_local_versions(tmp_path, lapse_server):
    assert check_lapse(url=lapse_module.settings.subsync.lapse_url, path="") == "2.5.1"

    exe = tmp_path / "lapse"
    exe.write_text(f"#!{sys.executable}\nprint('2.5.0')\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    assert check_lapse(url="", path=str(exe)) == "2.5.0"

    with pytest.raises(RuntimeError, match="not found"):
        check_lapse(url="", path=str(tmp_path / "missing"))

    with pytest.raises(RuntimeError, match="Invalid LAPSE URL"):
        check_lapse(url="ftp://lapse:8080", path="")


def _make_settings_test_client(monkeypatch, *, auth_type=None):
    from flask import Blueprint
    from api.system import settings as settings_api
    from app.config import settings as app_settings

    app = Flask(__name__)
    app.secret_key = "test-secret"
    bp = Blueprint("api", __name__, url_prefix="/api")
    api = Api(bp)
    api.add_namespace(settings_api.api_ns_system_settings, path="/")
    app.register_blueprint(bp)
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch, api_key="test-key")
    monkeypatch.setattr(app_settings.auth, "type", auth_type)
    return app.test_client(), settings_api


def test_system_lapse_test_endpoint(monkeypatch):
    client, _settings_api = _make_settings_test_client(monkeypatch, auth_type=None)

    monkeypatch.setattr(
        lapse_module,
        "check_lapse",
        lambda url="", path="": (
            "2.6.0"
            if url == "http://lapse:8080"
            else (_ for _ in ()).throw(RuntimeError("LAPSE executable not found"))
        ),
    )

    ok = client.post(
        "/api/system/lapse/test",
        headers={"X-API-KEY": "test-key"},
        data={"url": "http://lapse:8080", "path": ""},
    )
    assert ok.status_code == 200
    assert ok.get_json() == {
        "data": {"success": True, "message": "Connected to LAPSE 2.6.0"}
    }

    fail = client.post(
        "/api/system/lapse/test",
        headers={"X-API-KEY": "test-key"},
        data={"url": "", "path": "/missing/lapse"},
    )
    assert fail.status_code == 200
    assert fail.get_json() == {
        "data": {"success": False, "message": "LAPSE executable not found"}
    }


@pytest.mark.parametrize("auth_type", ["form", "basic"])
def test_system_lapse_test_endpoint_requires_password_confirmation(
    monkeypatch, auth_type
):
    from api import password_confirm

    client, _settings_api = _make_settings_test_client(monkeypatch, auth_type=auth_type)
    called = []
    monkeypatch.setattr(
        lapse_module,
        "check_lapse",
        lambda url="", path="": called.append((url, path)) or "2.6.0",
    )

    refused = client.post(
        "/api/system/lapse/test",
        headers={"X-API-KEY": "test-key"},
        data={"url": "", "path": "/bin/sh"},
    )
    assert refused.status_code == 403
    assert refused.get_json()["code"] == password_confirm.CONFIRM_PASSWORD_REASON
    assert called == []

    monkeypatch.setattr(password_confirm, "password_confirmation_live", lambda: True)
    confirmed = client.post(
        "/api/system/lapse/test",
        headers={"X-API-KEY": "test-key"},
        json={"url": "http://lapse:8080", "path": ""},
    )
    assert confirmed.status_code == 200
    assert confirmed.get_json() == {
        "data": {"success": True, "message": "Connected to LAPSE 2.6.0"}
    }
    assert called == [("http://lapse:8080", "")]


@pytest.mark.parametrize(
    "payload",
    [
        {"url": 123},
        {"path": ["x"]},
        {"url": True, "path": ""},
        {"url": "", "path": {"nested": "value"}},
        [1, 2, 3],
    ],
)
def test_system_lapse_test_endpoint_rejects_non_string_json_payloads(
    monkeypatch, payload
):
    client, _settings_api = _make_settings_test_client(monkeypatch, auth_type=None)
    called = []
    monkeypatch.setattr(
        lapse_module,
        "check_lapse",
        lambda url="", path="": called.append((url, path)) or "2.6.0",
    )

    response = client.post(
        "/api/system/lapse/test",
        headers={"X-API-KEY": "test-key"},
        json=payload,
    )
    assert response.status_code == 400
    assert response.get_json()["data"]["success"] is False
    assert called == []


def test_settings_lapse_path_is_password_confirmation_gated(monkeypatch):
    from api import password_confirm

    client, settings_api = _make_settings_test_client(monkeypatch, auth_type="form")
    assert "settings-subsync-lapse_path" in settings_api.GATED_SETTINGS_KEYS

    refused = client.post(
        "/api/system/settings",
        headers={"X-API-KEY": "test-key"},
        data={"settings-subsync-lapse_path": "/usr/local/bin/lapse"},
    )
    assert refused.status_code == 403
    assert refused.get_json()["code"] == password_confirm.CONFIRM_PASSWORD_REASON


def test_sync_subtitles_runs_lapse_inside_concurrent_sync_slot(
    tmp_path, monkeypatch, subtitle, in_memory_runner
):
    monkeypatch.setattr(
        lapse_module.settings.subsync,
        "lapse_path",
        _fake_lapse(tmp_path, 0, SOLID),
    )
    slot_events = []

    @contextmanager
    def fake_slot(job_id=None, owns_sync_job=True, cancel=None):
        slot_events.append(("enter", job_id, owns_sync_job))
        try:
            yield
        finally:
            slot_events.append(("exit", job_id, owns_sync_job))

    monkeypatch.setattr(
        sync_module.jobs_queue, "sync_execution_slot", fake_slot, raising=False
    )
    monkeypatch.setattr(
        sync_module, "publication_callback", lambda *args, **kwargs: lambda path: None
    )
    monkeypatch.setattr(subsyncer_module, "history_log_movie", lambda **kwargs: None)
    monkeypatch.setattr(
        subsyncer_module, "language_from_alpha2", lambda code: "English"
    )
    monkeypatch.setattr(
        subsyncer_module,
        "path_mappings",
        SimpleNamespace(path_replace_reverse_instance=lambda path, _id, _kind: path),
    )

    ok = sync_module.sync_subtitles(
        video_path=str(tmp_path / "Movie.mkv"),
        srt_path=str(subtitle),
        srt_lang="en",
        forced=False,
        hi=False,
        percent_score=0,
        radarr_id=1,
        job_id=42,
        force_sync=True,
        enabled_engines=["lapse"],
        track_job_progress=False,
    )

    assert ok is True
    assert slot_events == [("enter", 42, False), ("exit", 42, False)]
    assert subtitle.read_text(encoding="utf-8") == "synced"


def test_run_lapse_rejects_invalid_url_before_request(tmp_path, subtitle):
    with pytest.raises(RuntimeError, match="Invalid LAPSE URL"):
        run_lapse(
            video_path=str(tmp_path / "Movie.mkv"),
            source=str(tmp_path / "Movie.mkv"),
            srt_path=str(subtitle),
            output_path=tmp_path / "out.srt",
            options={"no_embedded": False, "audio_track": None, "sub_track": None},
            url="ftp://lapse:8080",
            path="",
        )
