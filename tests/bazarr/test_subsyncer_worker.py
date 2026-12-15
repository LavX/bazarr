# coding=utf-8

import logging
import os
import sys
import textwrap
import time
from threading import Event, Timer

import pytest

from app.jobs_queue import JobCancelled
from subtitles.tools import subsyncer as subsyncer_module
from subtitles.tools.subsync_engines import (
    InMemorySubsyncFailureStore,
    OUTPUT_MODE_KEEP_ALL,
    REASON_ENGINE_DECLINED,
    SubsyncEngineRunner,
    SyncEngineDeclinedError,
)
from subtitles.tools.subsyncer import SubSyncer


def _fake_worker(tmp_path, body):
    worker = tmp_path / "fake_worker.py"
    worker.write_text(
        textwrap.dedent(
            """
            import json, sys
            payload = json.loads(sys.stdin.read())
            def emit(message):
                print(json.dumps(message), flush=True)
            """
        )
        + textwrap.dedent(body),
        encoding="utf-8",
    )
    return str(worker)


def _pid_is_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_run_in_subprocess_forwards_progress_logs_and_returns_result(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(
        subsyncer_module,
        "WORKER_PATH",
        _fake_worker(
            tmp_path,
            """
            sys.stderr.write(json.dumps({"name": "ffsubsync.ffsubsync", "levelno": 20, "msg": "worker hello"}) + "\\n")
            sys.stderr.write("plain stderr line\\n")
            emit({"type": "progress", "processed": 5.0, "total": 10.0})
            emit({"type": "progress", "processed": 1.0, "total": None})
            emit({"type": "result", "result": {"retval": 0, "offset_seconds": 1.5,
                                               "framerate_scale_factor": 1.0, "args": payload["args"]}})
            """,
        ),
    )
    progress = []
    syncer = SubSyncer()
    syncer.progress_callback = lambda msg, val, total: progress.append(
        (msg, val, total)
    )

    with caplog.at_level(logging.INFO, logger="ffsubsync.ffsubsync"):
        result = syncer._run_ffsubsync_in_subprocess(
            ["video.mkv", "-i", "sub.srt"],
            engine_position=1,
            progress_total=2,
        )

    assert result["offset_seconds"] == 1.5
    assert result["args"] == ["video.mkv", "-i", "sub.srt"]
    assert progress == [("Running FFsubsync (1/2) (50%)", 0, 2)]
    assert any("worker hello" in rec.message for rec in caplog.records)


def test_run_in_subprocess_raises_on_worker_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        subsyncer_module,
        "WORKER_PATH",
        _fake_worker(
            tmp_path,
            """
            emit({"type": "error", "message": "it broke"})
            sys.exit(1)
            """,
        ),
    )

    with pytest.raises(RuntimeError, match="it broke"):
        SubSyncer()._run_ffsubsync_in_subprocess([])


def test_run_in_subprocess_raises_when_worker_crashes_without_result(
    tmp_path, monkeypatch
):
    pid_file = tmp_path / "worker.pid"
    monkeypatch.setattr(
        subsyncer_module,
        "WORKER_PATH",
        _fake_worker(
            tmp_path,
            f"""
            import os
            open({str(pid_file)!r}, "w").write(str(os.getpid()))
            sys.exit(3)
            """,
        ),
    )

    with pytest.raises(RuntimeError, match="code 3"):
        SubSyncer()._run_ffsubsync_in_subprocess([])

    worker_pid = int(pid_file.read_text(encoding="utf-8"))
    assert not _pid_is_alive(worker_pid)


def test_real_worker_loads_ffsubsync_and_reports_bad_arguments():
    # Runs the real worker module out of process without app imports.
    with pytest.raises(RuntimeError, match="arguments parsing failed"):
        SubSyncer()._run_ffsubsync_in_subprocess(["--this-option-does-not-exist"])


def test_run_in_subprocess_kills_worker_and_child_when_job_cancelled(
    tmp_path, monkeypatch
):
    pids_file = tmp_path / "pids.json"
    monkeypatch.setattr(
        subsyncer_module,
        "WORKER_PATH",
        _fake_worker(
            tmp_path,
            f"""
            import os, subprocess, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            with open({str(pids_file)!r}, "w") as f:
                json.dump({{"worker": os.getpid(), "child": child.pid}}, f)
            emit({{"type": "progress", "processed": 1.0, "total": 10.0}})
            time.sleep(60)
            emit({{"type": "result", "result": {{}}}})
            """,
        ),
    )
    cancel_event = Event()
    fake_job = type("FakeJob", (), {"cancel_event": cancel_event, "cancelled": False})()
    monkeypatch.setattr(
        subsyncer_module.jobs_queue,
        "get_job",
        lambda job_id: fake_job if job_id == 7 else None,
    )
    syncer = SubSyncer()
    syncer.job_id = 7

    def trigger_cancel():
        deadline = time.monotonic() + 5
        while not pids_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        fake_job.cancelled = True
        cancel_event.set()

    timer = Timer(0.1, trigger_cancel)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(JobCancelled):
            syncer._run_ffsubsync_in_subprocess([])
    finally:
        timer.cancel()

    assert time.monotonic() - started < 10
    if sys.platform != "win32" and pids_file.exists():
        import json

        pids = json.loads(pids_file.read_text(encoding="utf-8"))
        # Give OS a brief moment to complete process-group reap.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and (
            _pid_is_alive(pids["worker"]) or _pid_is_alive(pids["child"])
        ):
            time.sleep(0.05)
        assert not _pid_is_alive(pids["worker"])
        assert not _pid_is_alive(pids["child"])


def test_run_in_subprocess_aborts_before_spawn_if_already_cancelled(
    tmp_path, monkeypatch
):
    marker = tmp_path / "should_not_run"
    monkeypatch.setattr(
        subsyncer_module,
        "WORKER_PATH",
        _fake_worker(
            tmp_path,
            f"""
            open({str(marker)!r}, "w").write("ran")
            emit({{"type": "result", "result": {{}}}})
            """,
        ),
    )
    cancel_event = Event()
    cancel_event.set()
    fake_job = type("FakeJob", (), {"cancel_event": cancel_event, "cancelled": True})()
    monkeypatch.setattr(
        subsyncer_module.jobs_queue,
        "get_job",
        lambda job_id: fake_job if job_id == 9 else None,
    )
    syncer = SubSyncer()
    syncer.job_id = 9

    with pytest.raises(JobCancelled):
        syncer._run_ffsubsync_in_subprocess([])

    assert not marker.exists()


def test_run_in_subprocess_terminates_worker_on_timeout(tmp_path, monkeypatch):
    pid_file = tmp_path / "timeout_worker.pid"
    monkeypatch.setattr(
        subsyncer_module,
        "WORKER_PATH",
        _fake_worker(
            tmp_path,
            f"""
            import os, time
            open({str(pid_file)!r}, "w").write(str(os.getpid()))
            time.sleep(60)
            emit({{"type": "result", "result": {{}}}})
            """,
        ),
    )

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        SubSyncer()._run_ffsubsync_in_subprocess([], timeout=0.3)

    assert time.monotonic() - started < 10
    if pid_file.exists():
        worker_pid = int(pid_file.read_text(encoding="utf-8"))
        assert not _pid_is_alive(worker_pid)


def test_subsyncer_discards_partial_output_and_preserves_original_on_cancel(
    tmp_path, monkeypatch
):
    video = tmp_path / "Episode.mkv"
    video.write_text("video", encoding="utf-8")
    srt = tmp_path / "Episode.en.srt"
    srt.write_text("original", encoding="utf-8")

    monkeypatch.setattr(
        subsyncer_module, "usable_sync_engines", lambda engines: list(engines)
    )
    monkeypatch.setattr(subsyncer_module, "get_binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subsyncer_module.settings.subsync, "debug", False)
    monkeypatch.setattr(subsyncer_module.settings.subsync, "force_audio", False)
    monkeypatch.setattr(
        subsyncer_module.settings.subsync, "use_original_language", False
    )
    monkeypatch.setattr(
        subsyncer_module.settings.subsync, "auto_use_original_language", False
    )

    written_outputs = []

    def cancelled_worker(self, unparsed_args, **kwargs):
        out_idx = unparsed_args.index("-o") + 1
        out_path = unparsed_args[out_idx]
        written_outputs.append(out_path)
        with open(out_path, "w", encoding="utf-8") as handle:
            handle.write("partial")
        raise JobCancelled("cancelled by user", job_id=12)

    monkeypatch.setattr(SubSyncer, "_run_ffsubsync_in_subprocess", cancelled_worker)

    failure_store = InMemorySubsyncFailureStore()
    monkeypatch.setattr(
        subsyncer_module,
        "SubsyncEngineRunner",
        lambda: SubsyncEngineRunner(failure_store=failure_store),
    )

    with pytest.raises(JobCancelled):
        SubSyncer().sync(
            video_path=str(video),
            srt_path=str(srt),
            srt_lang="en",
            hi=False,
            forced=False,
            max_offset_seconds=60,
            no_fix_framerate=True,
            gss=False,
            enabled_engines=["ffsubsync"],
            output_mode="overwrite",
            write_history=False,
            job_id=12,
        )

    assert srt.read_text(encoding="utf-8") == "original"
    assert written_outputs and not os.path.exists(written_outputs[0])
    assert failure_store.failure_count(str(srt), "ffsubsync") == 0


def test_keep_all_with_isolated_ffsubsync_declined_autosubsync_and_alass(
    tmp_path, monkeypatch
):
    video = tmp_path / "Movie.mkv"
    video.write_text("video", encoding="utf-8")
    srt = tmp_path / "Movie.en.srt"
    srt.write_text("original", encoding="utf-8")

    monkeypatch.setattr(
        subsyncer_module, "usable_sync_engines", lambda engines: list(engines)
    )
    monkeypatch.setattr(subsyncer_module, "get_binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subsyncer_module.settings.subsync, "debug", False)
    monkeypatch.setattr(subsyncer_module.settings.subsync, "force_audio", False)
    monkeypatch.setattr(
        subsyncer_module.settings.subsync, "use_original_language", False
    )
    monkeypatch.setattr(
        subsyncer_module.settings.subsync, "auto_use_original_language", False
    )
    failure_store = InMemorySubsyncFailureStore()
    monkeypatch.setattr(
        subsyncer_module,
        "SubsyncEngineRunner",
        lambda: SubsyncEngineRunner(failure_store=failure_store),
    )

    def fake_ffsubsync_worker(self, unparsed_args, **kwargs):
        out_path = unparsed_args[unparsed_args.index("-o") + 1]
        with open(out_path, "w", encoding="utf-8") as handle:
            handle.write("ffsubsync synced")
        return {
            "retval": 0,
            "sync_was_successful": True,
            "offset_seconds": 0.4,
            "framerate_scale_factor": 1.0,
        }

    def fake_external(self, engine, output_path, video_path, no_fix_framerate):
        if engine == "autosubsync":
            raise SyncEngineDeclinedError("autosubsync", "quality 0.50 below 0.75")
        with open(output_path, "w", encoding="utf-8") as handle:
            handle.write("alass synced")
        return {"returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(
        SubSyncer, "_run_ffsubsync_in_subprocess", fake_ffsubsync_worker
    )
    monkeypatch.setattr(SubSyncer, "_run_external_engine", fake_external)

    result = SubSyncer().sync(
        video_path=str(video),
        srt_path=str(srt),
        srt_lang="en",
        hi=False,
        forced=False,
        max_offset_seconds=60,
        no_fix_framerate=True,
        gss=False,
        enabled_engines=["ffsubsync", "autosubsync", "alass"],
        output_mode=OUTPUT_MODE_KEEP_ALL,
        write_history=False,
    )

    assert result.success is True
    assert [r.engine for r in result.successful_results] == ["ffsubsync", "alass"]
    declined = [r for r in result.results if r.engine == "autosubsync"]
    assert len(declined) == 1
    assert declined[0].reason == REASON_ENGINE_DECLINED
    assert (tmp_path / "Movie.en.ffsubsync.srt").read_text(
        encoding="utf-8"
    ) == "ffsubsync synced"
    assert (tmp_path / "Movie.en.alass.srt").read_text(
        encoding="utf-8"
    ) == "alass synced"
    assert srt.read_text(encoding="utf-8") == "original"


def test_subsync_worker_main_protocol_and_error_paths(monkeypatch):
    import io
    import json
    import logging
    import sys
    import types
    from types import SimpleNamespace
    from subtitles.tools import subsync_worker

    class _FakeScalar:
        def item(self):
            return 1.25

    def _invoke_worker(stdin_text, *, run_fn=None, parse_fn=None):
        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        monkeypatch.setattr(subsync_worker, "_stdout", out_buf)
        monkeypatch.setattr(sys, "stdout", out_buf)
        monkeypatch.setattr(sys, "stderr", err_buf)
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
        if run_fn is not None or parse_fn is not None:
            fake_pkg = types.ModuleType("ffsubsync")
            fake_mod = types.ModuleType("ffsubsync.ffsubsync")

            class _Parser:
                def parse_args(self, args=None):
                    if parse_fn is not None:
                        return parse_fn(args)
                    return SimpleNamespace(args=args)

            fake_mod.make_parser = lambda: _Parser()
            fake_mod.run = run_fn or (
                lambda parsed, progress_handler=None: {"retval": 0}
            )
            monkeypatch.setitem(sys.modules, "ffsubsync", fake_pkg)
            monkeypatch.setitem(sys.modules, "ffsubsync.ffsubsync", fake_mod)
        try:
            rc = subsync_worker.main()
        finally:
            for handler in list(root.handlers):
                root.removeHandler(handler)
            for handler in saved_handlers:
                root.addHandler(handler)
            root.setLevel(saved_level)
        frames = [json.loads(line) for line in out_buf.getvalue().splitlines() if line]
        stderr_lines = [
            json.loads(line) for line in err_buf.getvalue().splitlines() if line
        ]
        return rc, frames, stderr_lines

    # 1. Happy path: progress callback, JSON stderr logging, numpy-like scalar
    def _ok_run(parsed, progress_handler=None):
        logging.getLogger("ffsubsync.ffsubsync").info("aligning %s", parsed.args[0])
        if progress_handler is not None:
            progress_handler(
                SimpleNamespace(processed_seconds=12.5, total_seconds=50.0)
            )
        return {"retval": 0, "offset_seconds": _FakeScalar(), "extra": object()}

    rc, frames, err_lines = _invoke_worker(
        json.dumps({"args": ["video.mkv", "-i", "in.srt"], "log_level": logging.INFO}),
        run_fn=_ok_run,
    )
    assert rc == 0
    assert frames[0] == {"type": "progress", "processed": 12.5, "total": 50.0}
    assert frames[1]["type"] == "result"
    assert frames[1]["result"]["offset_seconds"] == 1.25
    assert any("aligning video.mkv" in entry["msg"] for entry in err_lines)

    # 2. Invalid payload (non-list args)
    rc, frames, _ = _invoke_worker(json.dumps({"args": "not-a-list"}))
    assert rc == 1
    assert frames[0]["type"] == "error"
    assert "Invalid worker payload" in frames[0]["message"]

    # 3. Argument parsing SystemExit
    rc, frames, _ = _invoke_worker(
        json.dumps({"args": ["--bad-flag"]}),
        parse_fn=lambda _args: (_ for _ in ()).throw(SystemExit(2)),
    )
    assert rc == 1
    assert frames[0]["type"] == "error"
    assert "exit code 2" in frames[0]["message"]

    # 4. Unexpected runtime error
    rc, frames, _ = _invoke_worker(
        json.dumps({"args": ["video.mkv"]}),
        run_fn=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert rc == 1
    assert frames[0]["type"] == "error"
    assert "RuntimeError: boom" in frames[0]["message"]
