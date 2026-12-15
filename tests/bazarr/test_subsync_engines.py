# coding=utf-8

import logging
import inspect
import os
import pathlib
import pytest
import subprocess

import app.database  # noqa: F401


def _write(path, content):
    path.write_text(content, encoding="utf-8")


def test_overwrite_mode_stops_on_first_success(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_OVERWRITE,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
        engine_output_path,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")
    calls = []

    def execute(engine, output_path):
        calls.append(engine)
        if engine != "ffsubsync":
            raise AssertionError(f"{engine} should not run after first success")
        _write(output_path, "ffsubsync result")
        return {"offset_seconds": 0.5, "framerate_scale_factor": 1.0}

    result = SubsyncEngineRunner(InMemorySubsyncFailureStore()).run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_OVERWRITE,
        enabled_engines=["ffsubsync", "autosubsync", "alass"],
        execute_engine=execute,
    )

    assert calls == ["ffsubsync"]
    assert subtitle.read_text(encoding="utf-8") == "ffsubsync result"
    assert not engine_output_path(str(subtitle), "ffsubsync").exists()
    assert result.success
    assert [item.engine for item in result.successful_results] == ["ffsubsync"]


def test_overwrite_mode_preserves_existing_keep_all_outputs(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_OVERWRITE,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
        engine_output_path,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")
    ffsubsync_output = engine_output_path(str(subtitle), "ffsubsync")
    autosubsync_output = engine_output_path(str(subtitle), "autosubsync")
    alass_output = engine_output_path(str(subtitle), "alass")
    _write(ffsubsync_output, "existing ffsubsync")
    _write(autosubsync_output, "existing autosubsync")
    _write(alass_output, "existing alass")
    used_output_paths = []

    def execute(engine, output_path):
        used_output_paths.append(output_path)
        _write(output_path, "new overwrite result")
        return {}

    result = SubsyncEngineRunner(InMemorySubsyncFailureStore()).run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_OVERWRITE,
        enabled_engines=["ffsubsync", "autosubsync", "alass"],
        execute_engine=execute,
    )

    assert result.success
    assert subtitle.read_text(encoding="utf-8") == "new overwrite result"
    assert ffsubsync_output.read_text(encoding="utf-8") == "existing ffsubsync"
    assert autosubsync_output.read_text(encoding="utf-8") == "existing autosubsync"
    assert alass_output.read_text(encoding="utf-8") == "existing alass"
    assert used_output_paths[0] != ffsubsync_output


def test_keep_all_mode_runs_all_enabled_engines(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
        engine_output_path,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")
    calls = []

    def execute(engine, output_path):
        calls.append(engine)
        _write(output_path, f"{engine} result")
        return {"offset_seconds": 0, "framerate_scale_factor": 1.0}

    result = SubsyncEngineRunner(InMemorySubsyncFailureStore()).run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_KEEP_ALL,
        enabled_engines=["ffsubsync", "autosubsync", "alass"],
        execute_engine=execute,
    )

    assert calls == ["ffsubsync", "autosubsync", "alass"]
    assert subtitle.read_text(encoding="utf-8") == "original"
    assert (
        engine_output_path(str(subtitle), "ffsubsync").read_text(encoding="utf-8")
        == "ffsubsync result"
    )
    assert (
        engine_output_path(str(subtitle), "autosubsync").read_text(encoding="utf-8")
        == "autosubsync result"
    )
    assert (
        engine_output_path(str(subtitle), "alass").read_text(encoding="utf-8")
        == "alass result"
    )
    assert result.success
    assert [item.engine for item in result.successful_results] == [
        "ffsubsync",
        "autosubsync",
        "alass",
    ]


def test_existing_generated_output_is_skipped_until_force_resync(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
        engine_output_path,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")
    generated = engine_output_path(str(subtitle), "ffsubsync")
    _write(generated, "existing")
    os.utime(subtitle, (100, 100))
    os.utime(generated, (200, 200))
    calls = []

    def execute(engine, output_path):
        calls.append(engine)
        _write(output_path, "new result")
        return {}

    runner = SubsyncEngineRunner(InMemorySubsyncFailureStore())
    result = runner.run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_KEEP_ALL,
        enabled_engines=["ffsubsync"],
        execute_engine=execute,
    )

    assert calls == []
    assert generated.read_text(encoding="utf-8") == "existing"
    assert result.skipped_results[0].reason == "output_exists"

    forced = runner.run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_KEEP_ALL,
        enabled_engines=["ffsubsync"],
        execute_engine=execute,
        force_sync=True,
    )

    assert calls == ["ffsubsync"]
    assert generated.read_text(encoding="utf-8") == "new result"
    assert forced.success


def test_stale_keep_all_output_is_regenerated(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
        engine_output_path,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "new source")
    generated = engine_output_path(str(subtitle), "ffsubsync")
    _write(generated, "stale output")
    os.utime(generated, (100, 100))
    os.utime(subtitle, (200, 200))
    calls = []

    def execute(engine, output_path):
        calls.append(engine)
        _write(output_path, "fresh result")
        return {}

    result = SubsyncEngineRunner(InMemorySubsyncFailureStore()).run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_KEEP_ALL,
        enabled_engines=["ffsubsync"],
        execute_engine=execute,
    )

    assert calls == ["ffsubsync"]
    assert generated.read_text(encoding="utf-8") == "fresh result"
    assert result.success


def test_keep_all_output_with_recorded_failure_is_regenerated(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
        engine_output_path,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "source")
    generated = engine_output_path(str(subtitle), "ffsubsync")
    _write(generated, "failed output")
    os.utime(subtitle, (100, 100))
    os.utime(generated, (200, 200))

    store = InMemorySubsyncFailureStore()
    store.record_failure(str(subtitle), "ffsubsync", "previous failure")
    calls = []

    def execute(engine, output_path):
        calls.append(engine)
        _write(output_path, "recovered result")
        return {}

    result = SubsyncEngineRunner(store).run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_KEEP_ALL,
        enabled_engines=["ffsubsync"],
        execute_engine=execute,
    )

    assert calls == ["ffsubsync"]
    assert generated.read_text(encoding="utf-8") == "recovered result"
    assert result.success
    assert store.failure_count(str(subtitle), "ffsubsync") == 0


def test_generated_engine_file_is_not_used_as_source(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
        is_sync_engine_output,
    )

    subtitle = tmp_path / "Movie.en.ffsubsync.srt"
    _write(subtitle, "generated")

    def execute(engine, output_path):
        raise AssertionError("generated engine outputs must not be recursively synced")

    result = SubsyncEngineRunner(InMemorySubsyncFailureStore()).run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_KEEP_ALL,
        enabled_engines=["ffsubsync", "autosubsync", "alass"],
        execute_engine=execute,
    )

    assert is_sync_engine_output(str(subtitle))
    assert not result.success
    assert result.skipped_results[0].reason == "generated_source"


def test_failure_count_skips_after_three_and_resets_after_success(tmp_path):
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_OVERWRITE,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")
    store = InMemorySubsyncFailureStore()
    runner = SubsyncEngineRunner(store)
    calls = []

    def fail(engine, output_path):
        calls.append(engine)
        raise RuntimeError("boom")

    for _ in range(3):
        result = runner.run(
            srt_path=str(subtitle),
            output_mode=OUTPUT_MODE_OVERWRITE,
            enabled_engines=["ffsubsync"],
            execute_engine=fail,
        )
        assert not result.success

    assert calls == ["ffsubsync", "ffsubsync", "ffsubsync"]
    assert store.failure_count(str(subtitle), "ffsubsync") == 3

    skipped = runner.run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_OVERWRITE,
        enabled_engines=["ffsubsync"],
        execute_engine=fail,
    )

    assert calls == ["ffsubsync", "ffsubsync", "ffsubsync"]
    assert skipped.skipped_results[0].reason == "failure_threshold"

    def succeed(engine, output_path):
        calls.append(engine)
        _write(output_path, "recovered")
        return {}

    recovered = runner.run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_OVERWRITE,
        enabled_engines=["ffsubsync"],
        execute_engine=succeed,
        force_sync=True,
    )

    assert recovered.success
    assert subtitle.read_text(encoding="utf-8") == "recovered"
    assert store.failure_count(str(subtitle), "ffsubsync") == 0


def test_missing_optional_engine_is_skipped_without_failure_count(tmp_path):
    from subtitles.tools.subsync_engines import (
        MissingSyncEngineError,
        OUTPUT_MODE_KEEP_ALL,
        InMemorySubsyncFailureStore,
        SubsyncEngineRunner,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")
    store = InMemorySubsyncFailureStore()

    def missing(engine, output_path):
        raise MissingSyncEngineError(engine, "not found on PATH")

    result = SubsyncEngineRunner(store).run(
        srt_path=str(subtitle),
        output_mode=OUTPUT_MODE_KEEP_ALL,
        enabled_engines=["alass"],
        execute_engine=missing,
    )

    assert not result.success
    assert result.skipped_results[0].reason == "missing_engine"
    assert store.failure_count(str(subtitle), "alass") == 0


def test_external_engine_failure_includes_stderr(monkeypatch, tmp_path):
    from subtitles.tools.subsyncer import SubSyncer

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")

    def fail_run(*args, **kwargs):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=args[0],
            stderr="missing pkg_resources",
        )

    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which",
        lambda executable: f"/usr/bin/{executable}",
    )
    monkeypatch.setattr("subtitles.tools.subsyncer.subprocess.run", fail_run)

    syncer = SubSyncer()
    syncer.srtin = str(subtitle)
    syncer.reference = "/tmp/video.mkv"

    with pytest.raises(RuntimeError, match="missing pkg_resources"):
        syncer._run_external_engine(
            "alass", tmp_path / "Movie.en.alass.srt", "/tmp/video.mkv", True
        )


@pytest.mark.parametrize("no_fix_framerate", [False, True])
def test_sync_passes_framerate_setting_to_alass(
    monkeypatch, tmp_path, schema_session, no_fix_framerate
):
    from app import database as db_module
    from subtitles.tools.subsyncer import SubSyncer

    monkeypatch.setattr(db_module, "database", schema_session)
    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda executable: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        _write(pathlib.Path(command[3]), "synced")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("subtitles.tools.subsyncer.subprocess.run", run)
    subtitle = tmp_path / "Movie.en.srt"
    video = tmp_path / "Movie.mkv"
    _write(subtitle, "original")
    video.touch()

    result = SubSyncer().sync(
        video_path=str(video),
        srt_path=str(subtitle),
        srt_lang="en",
        hi=False,
        forced=False,
        max_offset_seconds="60",
        no_fix_framerate=no_fix_framerate,
        gss=False,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["alass"],
        write_history=False,
    )

    assert result.success
    assert len(commands) == 1
    assert commands[0][:3] == ["/usr/bin/alass", str(video), str(subtitle)]
    assert commands[0][4:] == (["-g"] if no_fix_framerate else [])


def test_sync_subtitles_reads_current_framerate_setting_and_honors_explicit_values(
    monkeypatch, tmp_path, schema_session
):
    from app import database as db_module
    from subtitles import sync as sync_module
    from subtitles.tools.subsyncer import SubSyncer

    monkeypatch.setattr(db_module, "database", schema_session)
    monkeypatch.setattr(
        "subtitles.tools.subsyncer.shutil.which", lambda executable: "/usr/bin/alass"
    )
    monkeypatch.setattr(SubSyncer, "_alass_environment", lambda self: {})
    monkeypatch.setattr(SubSyncer, "_log_sync_history", lambda self, **kwargs: None)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        _write(pathlib.Path(command[3]), "synced")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr("subtitles.tools.subsyncer.subprocess.run", run)
    video = tmp_path / "Movie.mkv"
    video.touch()
    for index, (setting, explicit, expected) in enumerate(
        [
            (True, None, True),
            (False, None, False),
            (True, False, False),
            (False, True, True),
        ]
    ):
        monkeypatch.setattr(sync_module.settings.subsync, "no_fix_framerate", setting)
        subtitle = tmp_path / f"Movie{index}.en.srt"
        _write(subtitle, "original")
        options = {} if explicit is None else {"no_fix_framerate": explicit}
        assert (
            sync_module.sync_subtitles(
                video_path=str(video),
                srt_path=str(subtitle),
                srt_lang="en",
                forced=False,
                hi=False,
                percent_score=0,
                force_sync=True,
                enabled_engines=["alass"],
                output_mode="overwrite",
                track_job_progress=False,
                callback=lambda: None,
                **options,
            )
            is True
        )
        assert commands[-1][4:] == (["-g"] if expected else [])
    assert len(commands) == 4


def test_autosubsync_engine_uses_python_api_without_multiprocessing(
    monkeypatch, tmp_path
):
    from subtitles.tools.subsyncer import SubSyncer

    subtitle = tmp_path / "Movie.en.srt"
    output = tmp_path / "Movie.en.autosubsync.srt"
    _write(subtitle, "original")
    calls = {}

    def synchronize(
        reference, subtitle_file, output_file, model_file, parallelism=None
    ):
        calls["reference"] = reference
        calls["subtitle_file"] = subtitle_file
        calls["output_file"] = output_file
        calls["model_file"] = model_file
        calls["parallelism"] = parallelism
        _write(output, "autosubsync result")
        return True

    monkeypatch.setattr(
        "subtitles.tools.subsyncer._autosubsync_model_file",
        lambda: "/models/trained-model.bin",
    )
    monkeypatch.setattr("subtitles.tools.subsyncer._run_autosubsync_api", synchronize)

    syncer = SubSyncer()
    syncer.srtin = str(subtitle)
    syncer.reference = "/tmp/video.mkv"

    result = syncer._run_external_engine("autosubsync", output, "/tmp/video.mkv", True)

    assert calls == {
        "reference": "/tmp/video.mkv",
        "subtitle_file": str(subtitle),
        "output_file": str(output),
        "model_file": "/models/trained-model.bin",
        "parallelism": 1,
    }
    assert result["success"] is True
    assert output.read_text(encoding="utf-8") == "autosubsync result"


def test_successful_sync_without_history_does_not_log_error(
    monkeypatch, tmp_path, caplog
):
    from subtitles.tools import subsyncer as subsyncer_module
    from subtitles.tools.subsync_engines import (
        RESULT_SUCCESS,
        SyncEngineResult,
        SyncRunResult,
    )

    subtitle = tmp_path / "Movie.en.srt"
    _write(subtitle, "original")

    class FakeRunner:
        def run(
            self,
            srt_path,
            output_mode,
            enabled_engines,
            execute_engine,
            force_sync=False,
            **source_options,
        ):
            result = SyncRunResult(source_path=srt_path, output_mode=output_mode)
            result.results = [
                SyncEngineResult(
                    engine="autosubsync",
                    status=RESULT_SUCCESS,
                    output_path=str(tmp_path / "Movie.en.autosubsync.srt"),
                )
            ]
            return result

    monkeypatch.setattr(subsyncer_module, "SubsyncEngineRunner", FakeRunner)

    syncer = subsyncer_module.SubSyncer()
    with caplog.at_level(logging.ERROR):
        result = syncer.sync(
            video_path=str(tmp_path / "Movie.mkv"),
            srt_path=str(subtitle),
            srt_lang="en",
            hi=False,
            forced=False,
            max_offset_seconds="60",
            no_fix_framerate=True,
            gss=True,
            write_history=False,
        )

    assert result.success
    assert "BAZARR unable to sync subtitles" not in caplog.text


@pytest.fixture
def successful_sync_inputs(monkeypatch, tmp_path, schema_session, languages_loaded):
    from app import database as db_module
    from subtitles.tools.subsyncer import SubSyncer

    monkeypatch.setattr(db_module, "database", schema_session)

    def align(self, engine, output_path, video_path, no_fix_framerate):
        _write(output_path, "aligned")
        return {"offset_seconds": 1.5}

    monkeypatch.setattr(SubSyncer, "_run_external_engine", align)
    subtitle = tmp_path / "Movie.en.srt"
    video = tmp_path / "Movie.mkv"
    _write(subtitle, "original")
    video.touch()
    return dict(
        video_path=str(video),
        srt_path=str(subtitle),
        srt_lang="en",
        hi=False,
        forced=False,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["alass"],
    )


@pytest.mark.parametrize(
    "arr_instance_id, radarr_id", [(None, None), (7, None), (7, 42)]
)
def test_sync_history_requires_a_media_id(
    successful_sync_inputs,
    schema_session,
    monkeypatch,
    caplog,
    arr_instance_id,
    radarr_id,
):
    from app.database import TableHistoryMovie
    from radarr import history
    from subtitles.tools.subsyncer import SubSyncer

    monkeypatch.setattr(history, "database", schema_session)
    monkeypatch.setattr(history, "event_stream", lambda **kwargs: None)

    result = SubSyncer().sync(
        **successful_sync_inputs,
        max_offset_seconds="60",
        no_fix_framerate=True,
        gss=True,
        arr_instance_id=arr_instance_id,
        radarr_id=radarr_id,
    )

    assert result.success
    assert "skipping movie history insert" not in caplog.text
    rows = schema_session.query(TableHistoryMovie).all()
    assert [(row.action, row.arr_instance_id, row.radarrId) for row in rows] == (
        [] if radarr_id is None else [(5, 7, 42)]
    )


@pytest.mark.parametrize("with_callback", [False, True])
def test_ownerless_keep_all_reports_missing_indexer_or_uses_the_callback(
    successful_sync_inputs, caplog, with_callback
):
    from subtitles.sync import sync_subtitles

    original = pathlib.Path(successful_sync_inputs["srt_path"])
    generated = original.with_name("Movie.en.alass.srt")
    indexed = []
    callback = (
        (lambda: indexed.append(generated.read_text(encoding="utf-8")))
        if with_callback
        else None
    )

    assert (
        sync_subtitles(
            **successful_sync_inputs,
            percent_score=0,
            track_job_progress=False,
            callback=callback,
        )
        is True
    )
    assert generated.read_text(encoding="utf-8") == "aligned"
    assert original.read_text(encoding="utf-8") == "original"
    assert indexed == (["aligned"] if with_callback else [])
    assert ("provide an indexing callback" in caplog.text) is not with_callback


def test_sync_subtitles_queues_manual_sync_as_progress_job(mocker):
    from subtitles import sync as sync_module

    mock_jobs_queue = mocker.patch.object(sync_module, "jobs_queue")
    mock_jobs_queue.add_job_from_function.return_value = 42

    result = sync_module.sync_subtitles(
        video_path="/video.mkv",
        srt_path="/subtitle.hu.srt",
        srt_lang="hu",
        forced=False,
        hi=False,
        percent_score=0,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["ffsubsync", "autosubsync"],
    )

    assert result is False
    mock_jobs_queue.add_job_from_function.assert_called_once_with(
        "Syncing /subtitle.hu.srt",
        is_progress=True,
        progress_max=2,
    )


def test_sync_subtitles_queue_path_has_only_signature_locals(mocker):
    from subtitles import sync as sync_module

    class IntrospectingJobsQueue:
        def add_job_from_function(
            self, job_name, is_progress, progress_max=0, wait_for_completion=False
        ):
            caller_frame = inspect.currentframe().f_back
            caller_signature = inspect.signature(
                inspect.getmodule(caller_frame.f_code).__dict__[
                    caller_frame.f_code.co_name
                ]
            )
            caller_signature.bind(**caller_frame.f_locals)
            assert caller_frame.f_locals["no_fix_framerate"] is None
            return 42

    mocker.patch.object(sync_module, "jobs_queue", IntrospectingJobsQueue())

    result = sync_module.sync_subtitles(
        video_path="/video.mkv",
        srt_path="/subtitle.hu.srt",
        srt_lang="hu",
        forced=False,
        hi=False,
        percent_score=0,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["ffsubsync", "autosubsync"],
    )

    assert result is False


def test_sync_subtitles_does_not_queue_generated_sync_output(mocker):
    from subtitles import sync as sync_module

    mock_jobs_queue = mocker.patch.object(sync_module, "jobs_queue")

    result = sync_module.sync_subtitles(
        video_path="/video.mkv",
        srt_path="/subtitle.hu.ffsubsync.srt",
        srt_lang="hu",
        forced=False,
        hi=False,
        percent_score=0,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["ffsubsync", "autosubsync"],
    )

    assert result is sync_module.SYNC_SKIPPED
    mock_jobs_queue.add_job_from_function.assert_not_called()


def test_sync_subtitles_reports_engine_progress(mocker):
    from subtitles import sync as sync_module
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        RESULT_SUCCESS,
        SyncEngineResult,
        SyncRunResult,
    )

    mock_jobs_queue = mocker.patch.object(sync_module, "jobs_queue")
    sync_result = SyncRunResult(
        source_path="/subtitle.hu.srt", output_mode=OUTPUT_MODE_KEEP_ALL
    )
    sync_result.results = [
        SyncEngineResult(
            engine="autosubsync",
            status=RESULT_SUCCESS,
            output_path="/subtitle.hu.autosubsync.srt",
        ),
    ]

    class FakeSubSyncer:
        def sync(self, **kwargs):
            kwargs["progress_callback"]("Running Autosubsync (1/1)", 0, 1)
            kwargs["progress_callback"]("Finished Autosubsync (1/1)", 1, 1)
            return sync_result

    mocker.patch.object(sync_module, "SubSyncer", return_value=FakeSubSyncer())

    result = sync_module.sync_subtitles(
        video_path="/video.mkv",
        srt_path="/subtitle.hu.srt",
        srt_lang="hu",
        forced=False,
        hi=False,
        percent_score=0,
        job_id=99,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["autosubsync"],
    )

    assert result is True
    progress_calls = [
        call.kwargs for call in mock_jobs_queue.update_job_progress.call_args_list
    ]
    assert {
        "job_id": 99,
        "progress_value": 0,
        "progress_max": 1,
        "progress_message": "Preparing synchronization",
    } in progress_calls
    assert {
        "job_id": 99,
        "progress_value": 0,
        "progress_max": 1,
        "progress_message": "Running Autosubsync (1/1)",
    } in progress_calls
    assert {
        "job_id": 99,
        "progress_value": 1,
        "progress_max": 1,
        "progress_message": "Finished Autosubsync (1/1)",
    } in progress_calls
    assert {
        "job_id": 99,
        "progress_value": "max",
        "progress_message": "Sync complete",
    } in progress_calls


def test_sync_subtitles_indexes_keep_all_outputs_without_callback(mocker):
    from subtitles import sync as sync_module
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        RESULT_SUCCESS,
        SyncEngineResult,
        SyncRunResult,
    )

    sync_result = SyncRunResult(
        source_path="/subtitle.hu.srt", output_mode=OUTPUT_MODE_KEEP_ALL
    )
    sync_result.results = [
        SyncEngineResult(
            engine="ffsubsync",
            status=RESULT_SUCCESS,
            output_path="/subtitle.hu.ffsubsync.srt",
        ),
    ]

    class FakeSubSyncer:
        def sync(self, **kwargs):
            return sync_result

    mocker.patch.object(sync_module, "SubSyncer", return_value=FakeSubSyncer())
    mock_index = mocker.patch.object(sync_module, "_index_keep_all_outputs")

    result = sync_module.sync_subtitles(
        video_path="/video.mkv",
        srt_path="/subtitle.hu.srt",
        srt_lang="hu",
        forced=False,
        hi=False,
        percent_score=0,
        sonarr_series_id=10,
        sonarr_episode_id=20,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["ffsubsync"],
        track_job_progress=False,
    )

    assert result is True
    mock_index.assert_called_once_with(
        "/video.mkv",
        sonarr_series_id=10,
        sonarr_episode_id=20,
        radarr_id=None,
        arr_instance_id=None,
    )


def test_sync_subtitles_marks_skipped_progress_complete(mocker):
    from subtitles import sync as sync_module

    mock_jobs_queue = mocker.patch.object(sync_module, "jobs_queue")

    result = sync_module.sync_subtitles(
        video_path="/video.mkv",
        srt_path="/subtitle.hu.srt",
        srt_lang="hu",
        forced=True,
        hi=False,
        percent_score=0,
        job_id=99,
        force_sync=True,
        enabled_engines=["ffsubsync", "autosubsync"],
    )

    assert result is sync_module.SYNC_SKIPPED
    progress_calls = [
        call.kwargs for call in mock_jobs_queue.update_job_progress.call_args_list
    ]
    assert {
        "job_id": 99,
        "progress_value": "max",
        "progress_message": "Sync skipped",
    } in progress_calls
    mock_jobs_queue.update_job_name.assert_any_call(
        job_id=99,
        new_job_name="Skipped sync for /subtitle.hu.srt",
    )


def test_subsyncer_reports_engine_progress(monkeypatch, tmp_path, schema_session):
    from app import database as db_module
    from subtitles.tools.subsyncer import SubSyncer

    monkeypatch.setattr(db_module, "database", schema_session)

    subtitle = tmp_path / "Movie.hu.srt"
    _write(subtitle, "original")
    (tmp_path / "Movie.mkv").touch()
    progress = []

    def fake_engine(self, output_path, **kwargs):
        _write(output_path, "synced")
        return {}

    monkeypatch.setattr(SubSyncer, "_run_ffsubsync_engine", fake_engine)

    result = SubSyncer().sync(
        video_path=str(tmp_path / "Movie.mkv"),
        srt_path=str(subtitle),
        srt_lang="hu",
        hi=False,
        forced=False,
        max_offset_seconds="60",
        no_fix_framerate=True,
        gss=True,
        force_sync=True,
        output_mode="keep_all",
        enabled_engines=["ffsubsync"],
        write_history=False,
        progress_callback=lambda message, value, total: progress.append(
            (message, value, total)
        ),
    )

    assert result.success
    assert progress == [
        ("Preparing synchronization", 0, 1),
        ("Running FFsubsync (1/1)", 0, 1),
        ("Finished FFsubsync (1/1)", 1, 1),
        ("Saving synchronized subtitle", None, None),
    ]


@pytest.mark.parametrize(
    "filename",
    ["Movie.en.ffsubsync.srt", "Movie.en.autosubsync.srt", "Movie.en.alass.srt"],
)
def test_sync_engine_output_detection(filename):
    from subtitles.tools.subsync_engines import is_sync_engine_output

    assert is_sync_engine_output(filename)


@pytest.mark.parametrize(
    "filename",
    [
        "Movie.ffsubsync.Release.en.srt",
        "Movie.alass.Source.hu.srt",
        "Movie.autosubsync.cut.en.hi.srt",
    ],
)
def test_sync_engine_output_detection_ignores_engine_tokens_in_titles(filename):
    from subtitles.tools.subsync_engines import is_sync_engine_output

    assert not is_sync_engine_output(filename)


def test_sync_engine_outputs_keep_language_modifier():
    from subtitles.indexer.utils import subtitle_language_with_sync_modifier

    assert (
        subtitle_language_with_sync_modifier("en", "Movie.en.ffsubsync.srt")
        == "en:sync-ffsubsync"
    )
    assert (
        subtitle_language_with_sync_modifier("en:hi", "Movie.en.hi.autosubsync.srt")
        == "en:hi:sync-autosubsync"
    )
    assert (
        subtitle_language_with_sync_modifier("en:forced", "Movie.en.forced.alass.srt")
        == "en:forced:sync-alass"
    )
    assert subtitle_language_with_sync_modifier("en", "Movie.en.srt") == "en"


def test_sync_engine_language_key_allows_existing_modifiers():
    from subtitles.tools.subsync_engines import is_sync_engine_language_key

    assert is_sync_engine_language_key("en:sync-ffsubsync")
    assert is_sync_engine_language_key("en:hi:sync-ffsubsync")
    assert is_sync_engine_language_key("en:forced:sync-alass")
    assert not is_sync_engine_language_key("en:hi")


def test_add_sync_engine_outputs_indexes_generated_files(tmp_path):
    from subzero.language import Language

    from subtitles.indexer.utils import (
        add_sync_engine_outputs,
        subtitle_language_with_sync_modifier,
    )

    _write(tmp_path / "Movie.hu.srt", "original")
    _write(tmp_path / "Movie.hu.ffsubsync.srt", "ffsubsync")
    _write(tmp_path / "Movie.hu.alass.srt", "alass")

    subtitles = {"Movie.hu.srt": Language.fromietf("hu")}
    result = add_sync_engine_outputs(str(tmp_path), subtitles)

    assert set(result) == {
        "Movie.hu.srt",
        "Movie.hu.ffsubsync.srt",
        "Movie.hu.alass.srt",
    }
    assert (
        subtitle_language_with_sync_modifier(
            str(result["Movie.hu.ffsubsync.srt"]),
            "Movie.hu.ffsubsync.srt",
        )
        == "hu:sync-ffsubsync"
    )
    assert (
        subtitle_language_with_sync_modifier(
            str(result["Movie.hu.alass.srt"]),
            "Movie.hu.alass.srt",
        )
        == "hu:sync-alass"
    )


@pytest.mark.parametrize("engine", ["ffsubsync", "autosubsync", "ALASS"])
@pytest.mark.parametrize(
    "extension", ["srt", "sub", "smi", "txt", "ssa", "ASS", "mpl", "vtt"]
)
@pytest.mark.parametrize(
    "suffix, basename, hi, forced",
    [
        ("en", "en", False, False),
        ("en.HI", "en", True, False),
        ("hu.sdh", "hu", True, False),
        ("fr.cc", "fr", True, False),
        ("pt_BR.forced", "pt-BR", False, True),
        ("pb.forced.hi", "pt-BR", True, True),
    ],
)
def test_sync_output_owner_filter_preserves_language_and_format(
    tmp_path, engine, extension, suffix, basename, hi, forced
):
    from subtitles.indexer.utils import add_sync_engine_outputs

    filename = f"Movie.Release.{suffix}.{engine}.{extension}"
    _write(tmp_path / filename, "subtitle")
    _write(
        tmp_path / f"Movie.Release.Extended.{suffix}.{engine}.{extension}", "sibling"
    )
    _write(tmp_path / f"Movie.{suffix}.{engine}.{extension}", "shorter stem")

    result = add_sync_engine_outputs(
        str(tmp_path), {}, video_filename="Movie.Release.mkv"
    )

    assert set(result) == {filename}
    language = result[filename]
    assert language.basename == basename
    assert language.hi is hi
    assert language.forced is forced


def test_sync_output_owner_filter_preserves_existing_entries_and_is_idempotent(
    tmp_path,
):
    from subzero.language import Language
    from subtitles.indexer.utils import add_sync_engine_outputs

    original = Language.fromietf("hu")
    existing = Language.fromietf("de")
    subtitles = {
        "Movie.hu.srt": original,
        "Movie.en.alass.srt": existing,
        "Existing.en.srt": Language.fromietf("en"),
    }
    for filename in [
        "Movie.hu.srt",
        "Movie.en.alass.srt",
        "Movie.en.ffsubsync.srt",
        "Other.en.alass.srt",
        "Movie.en.unknown.srt",
        "Movie.en.alass.mkv",
        "Movie.invalid.alass.srt",
        "Movie.en.combined-hu.alass.srt",
    ]:
        _write(tmp_path / filename, "subtitle")
    (tmp_path / "Movie.fr.alass.srt").mkdir()

    result = add_sync_engine_outputs(
        str(tmp_path), subtitles, video_filename="Movie.mkv"
    )
    assert result is subtitles
    assert set(result) == {
        "Movie.hu.srt",
        "Movie.en.alass.srt",
        "Existing.en.srt",
        "Movie.en.ffsubsync.srt",
    }
    assert result["Movie.hu.srt"] is original
    assert result["Movie.en.alass.srt"] is existing
    first_scan = result.copy()

    assert (
        add_sync_engine_outputs(str(tmp_path), result, video_filename="Movie.mkv")
        == first_scan
    )
    assert (
        add_sync_engine_outputs(
            str(tmp_path / "missing"), result, video_filename="Movie.mkv"
        )
        == first_scan
    )


@pytest.mark.parametrize(
    "video,subtitle",
    [
        ("Movie.mkv", "movie.en.ffsubsync.srt"),
        ("\u00c9pisode.mkv", "E\u0301PISODE.en.ffsubsync.srt"),
        ("E\u0301pisode.mkv", "\u00e9pisode.en.ffsubsync.srt"),
    ],
)
def test_sync_output_owner_uses_case_and_unicode_normalization(
    tmp_path, video, subtitle
):
    from subtitles.indexer.utils import add_sync_engine_outputs

    _write(tmp_path / subtitle, "subtitle")
    _write(tmp_path / subtitle.replace(".en.", ".Extended.en."), "sibling")
    assert set(add_sync_engine_outputs(str(tmp_path), {}, video_filename=video)) == {
        subtitle
    }


@pytest.mark.parametrize("stem", ["Movie", "Movie.en", "Movie.hi", "Movie.forced"])
def test_sync_output_keeps_complete_actual_owner_stem(tmp_path, stem):
    from subtitles.indexer.utils import add_sync_engine_outputs

    for sibling in [
        "Movie",
        "Movie.en",
        "Movie.hi",
        "Movie.forced",
        "Movie.en.Extended",
    ]:
        _write(tmp_path / f"{sibling}.mkv", "video")
        _write(tmp_path / f"{sibling}.ffsubsync.srt", "subtitle")
    result = add_sync_engine_outputs(str(tmp_path), {}, video_filename=f"{stem}.mkv")
    assert result == {f"{stem}.ffsubsync.srt": None}


@pytest.mark.parametrize(
    "video_stem,subtitle_stem,sibling_stem",
    [
        ("Movie", "movie", "MOVIE.EN"),
        ("\u00c9pisode", "E\u0301PISODE", "\u00e9pisode.en"),
        ("E\u0301pisode", "\u00e9pisode", "E\u0301PISODE.EN"),
    ],
)
@pytest.mark.parametrize(
    "sibling_kind",
    ["media", "directory", "media-alias", "directory-alias", "non-media", "absent"],
)
def test_tagged_sync_output_defers_only_to_an_actual_media_owner(
    tmp_path, monkeypatch, video_stem, subtitle_stem, sibling_stem, sibling_kind
):
    from subtitles.indexer.utils import add_sync_engine_outputs

    media_folder = tmp_path / "media"
    media_folder.mkdir()
    subtitle_folder = tmp_path / "subtitles"
    subtitle_folder.mkdir()
    video = media_folder / f"{video_stem}.mkv"
    _write(video, "video")
    _write(media_folder / f"{sibling_stem}.Extended.mkv", "prefix sibling")
    sibling = media_folder / f"{sibling_stem}.MP4"
    if sibling_kind == "media":
        _write(sibling, "video")
    elif sibling_kind == "directory":
        sibling.mkdir()
    elif sibling_kind.endswith("-alias"):
        sibling = tmp_path / "resolved" / sibling.name
        sibling.parent.mkdir()
        if sibling_kind == "media-alias":
            _write(sibling, "video")
        else:
            sibling.mkdir()
        (media_folder / "Alias.mp4").symlink_to(
            sibling, target_is_directory=sibling_kind == "directory-alias"
        )
    elif sibling_kind == "non-media":
        _write(media_folder / f"{sibling_stem}.txt", "not a video")
    subtitle = f"{subtitle_stem}.en.ffsubsync.srt"
    _write(subtitle_folder / subtitle, "subtitle")

    from types import SimpleNamespace
    from unittest.mock import Mock
    from app import database as db_module
    from app.config import settings
    from utilities.path_mappings import path_mappings

    monkeypatch.setattr(settings.general, "subfolder", "absolute")
    monkeypatch.setattr(settings.general, "subfolder_custom", str(subtitle_folder))
    rows = [
        SimpleNamespace(path=str(path), arr_instance_id=None)
        for path in media_folder.iterdir()
        if path.is_file() and path.suffix.lower() in (".mkv", ".mp4")
    ]
    db = Mock()

    def execute(statement):
        model = statement.column_descriptions[0]["entity"]
        selected = [] if model is db_module.TableSportsEvents else rows
        return SimpleNamespace(all=lambda: selected)

    db.execute.side_effect = execute
    monkeypatch.setattr(db_module, "database", db)
    monkeypatch.setattr(
        path_mappings, "path_replace_instance", lambda path, *args: path
    )
    result = add_sync_engine_outputs(str(subtitle_folder), {}, video_path=str(video))

    if sibling_kind in ("media", "media-alias"):
        assert result == {}
        assert add_sync_engine_outputs(
            str(subtitle_folder), {}, video_path=str(sibling)
        ) == {subtitle: None}
    else:
        assert set(result) == {subtitle}
        assert result[subtitle].basename == "en"


def test_cleanup_preserves_output_claimed_locally_during_registered_ownership_lookup(
    tmp_path, monkeypatch
):
    from app.config import settings
    from subtitles.tools.subsync_engines import (
        engine_output_path,
        plan_sync_output_cleanup,
        quarantine_sync_outputs,
    )

    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(settings.general, "subfolder_custom", "")
    video = tmp_path / "Movie.mkv"
    source = tmp_path / "Movie.en.srt"
    generated = engine_output_path(source, "ffsubsync")
    other_generated = engine_output_path(source, "alass")
    arriving_video = tmp_path / "Movie.en.ffsubsync.mkv"
    _write(video, "video")
    _write(source, "New subtitle")
    _write(generated, "Claimed generated subtitle")
    _write(other_generated, "Obsolete generated subtitle")
    prepared = plan_sync_output_cleanup(str(video), str(source))

    def registered_ownership_is_current(output):
        if output == generated:
            _write(arriving_video, "Arriving video")
        return True

    quarantine_sync_outputs(
        str(video),
        str(source),
        prepared=prepared,
        output_is_current=registered_ownership_is_current,
    )

    assert arriving_video.read_text(encoding="utf-8") == "Arriving video"
    assert generated.read_text(encoding="utf-8") == "Claimed generated subtitle"
    assert source.read_text(encoding="utf-8") == "New subtitle"
    assert not other_generated.exists()
    quarantined = list(tmp_path.glob(".bazarr-sync-obsolete-*.bak"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == "Obsolete generated subtitle"


def test_preview_workspace_is_recognized_only_where_it_was_opened(tmp_path):
    """A preview namespace is what this process opened, never what a name says."""
    from subtitles.tools.subsync_engines import (
        PREVIEW_WORKSPACE_PREFIX,
        create_preview_workspace,
        discard_preview_workspace,
        is_preview_destination,
    )

    lookalike = tmp_path / f"{PREVIEW_WORKSPACE_PREFIX}forged"
    lookalike.mkdir()
    _write(lookalike / "Movie.en.srt", "subtitle")
    assert not is_preview_destination(str(lookalike / "Movie.en.ffsubsync.srt"))
    assert not is_preview_destination(str(tmp_path / "Movie.en.ffsubsync.srt"))

    workspace = create_preview_workspace()
    try:
        assert is_preview_destination(
            os.path.join(workspace, "bazarr_sync_ab.ffsubsync.srt")
        )
        assert not is_preview_destination(
            os.path.join(workspace, "nested", "bazarr_sync_ab.srt")
        )
    finally:
        discard_preview_workspace(workspace)
    assert not os.path.exists(workspace)
    assert not is_preview_destination(
        os.path.join(workspace, "bazarr_sync_ab.ffsubsync.srt")
    )


def test_discard_preview_workspace_ignores_a_directory_it_never_opened(tmp_path):
    from subtitles.tools.subsync_engines import (
        PREVIEW_WORKSPACE_PREFIX,
        discard_preview_workspace,
    )

    media_folder = tmp_path / f"{PREVIEW_WORKSPACE_PREFIX}library"
    media_folder.mkdir()
    _write(media_folder / "Movie.mkv", "video")
    discard_preview_workspace(str(media_folder))
    discard_preview_workspace(None)
    assert (media_folder / "Movie.mkv").is_file()


def test_preview_owns_its_destination_while_a_library_source_still_proves_ownership(
    tmp_path,
):
    """The editor's temporary name is owned in a workspace and nowhere else."""
    from subtitles.tools.subsync_engines import (
        SubtitlePublication,
        create_preview_workspace,
        discard_preview_workspace,
        engine_output_path,
        subtitle_source_version,
    )

    video = tmp_path / "Movie.mkv"
    _write(video, "video")
    stray = tmp_path / "bazarr_sync_ab12.srt"
    _write(stray, "subtitle")
    publication = SubtitlePublication(
        str(video), str(stray), subtitle_source_version(str(stray))
    )
    assert not publication.preview
    assert not publication.destination_unchanged(
        engine_output_path(str(stray), "ffsubsync")
    )

    owned = tmp_path / "Movie.en.srt"
    _write(owned, "subtitle")
    publication = SubtitlePublication(
        str(video), str(owned), subtitle_source_version(str(owned))
    )
    assert not publication.preview
    assert publication.destination_unchanged(
        engine_output_path(str(owned), "ffsubsync")
    )

    workspace = create_preview_workspace()
    try:
        preview_source = os.path.join(workspace, "bazarr_sync_ab12.srt")
        _write(pathlib.Path(preview_source), "subtitle")
        publication = SubtitlePublication(
            str(video), preview_source, subtitle_source_version(preview_source)
        )
        assert publication.preview
        assert publication.destination_unchanged(
            engine_output_path(preview_source, "ffsubsync")
        )
    finally:
        discard_preview_workspace(workspace)


@pytest.mark.parametrize("folder_mode", ["current", "relative", "absolute"])
def test_symlink_sidecars_use_the_logical_name_and_folder(
    tmp_path, monkeypatch, folder_mode
):
    from app.config import settings
    from media_sources.indexer import SourceOutputOwnerIndex
    from subtitles.tools.subsync_engines import sync_output_owner_is_unique

    target = tmp_path / "physical" / "Target.mkv"
    target.parent.mkdir()
    _write(target, "video")
    logical = tmp_path / "library" / "Linked.mkv"
    logical.parent.mkdir()
    logical.symlink_to(target)
    custom = tmp_path / "subtitles" if folder_mode == "absolute" else "Subs"
    monkeypatch.setattr(settings.general, "subfolder", folder_mode)
    monkeypatch.setattr(settings.general, "subfolder_custom", str(custom))
    directory = (
        logical.parent
        if folder_mode == "current"
        else tmp_path / "subtitles"
        if folder_mode == "absolute"
        else logical.parent / "Subs"
    )
    directory.mkdir(exist_ok=True)
    index = SourceOutputOwnerIndex()
    index._owners = index._map_source_owners([str(logical)])
    index._loaded = True

    assert sync_output_owner_is_unique(
        str(logical), str(directory / "Linked.en.srt"), index
    )
    assert {owner for owners in index._owners.values() for owner in owners} == {
        str(target)
    }
    assert not sync_output_owner_is_unique(
        str(logical), str(directory / "Target.en.srt"), index
    )
    assert not sync_output_owner_is_unique(
        str(logical), str(target.parent / "Linked.en.srt"), index
    )
    target.unlink()
    assert not sync_output_owner_is_unique(
        str(logical), str(directory / "Linked.en.srt"), index
    )


def test_symlink_sidecar_conflicts_use_logical_names_and_physical_owners(
    tmp_path, monkeypatch
):
    from app.config import settings
    from media_sources.indexer import SourceOutputOwnerIndex
    from subtitles.tools.subsync_engines import sync_output_owner_is_unique

    target = tmp_path / "physical" / "Target.mkv"
    other_target = tmp_path / "physical" / "Other.mkv"
    target.parent.mkdir()
    _write(target, "video")
    _write(other_target, "other video")
    logical = tmp_path / "library" / "Linked.mkv"
    logical.parent.mkdir()
    logical.symlink_to(target)
    sibling = logical.with_suffix(".en.mkv")
    sibling.symlink_to(other_target)
    monkeypatch.setattr(settings.general, "subfolder", "current")
    index = SourceOutputOwnerIndex()
    index._owners = index._map_source_owners([str(logical), str(sibling)])
    index._loaded = True

    assert not sync_output_owner_is_unique(
        str(logical), str(logical.with_suffix(".en.srt")), index
    )


def test_keep_all_job_name_does_not_claim_original_was_overwritten():
    from subtitles.sync import _sync_complete_job_name
    from subtitles.tools.subsync_engines import (
        OUTPUT_MODE_KEEP_ALL,
        RESULT_SUCCESS,
        SyncEngineResult,
        SyncRunResult,
    )

    result = SyncRunResult(
        source_path="/subs/movie.hu.srt", output_mode=OUTPUT_MODE_KEEP_ALL
    )
    result.results = [
        SyncEngineResult(
            engine="ffsubsync",
            status=RESULT_SUCCESS,
            output_path="/subs/movie.hu.ffsubsync.srt",
        ),
        SyncEngineResult(
            engine="alass",
            status=RESULT_SUCCESS,
            output_path="/subs/movie.hu.alass.srt",
        ),
    ]

    assert _sync_complete_job_name("/subs/movie.hu.srt", result) == (
        "Generated 2 sync outputs for /subs/movie.hu.srt"
    )


def test_normalize_subtitle_language_variant_preserves_sync_modifier():
    from subtitles.indexer.utils import normalize_subtitle_language_variant

    assert normalize_subtitle_language_variant("en:sync-alass") == "en:sync-alass"
