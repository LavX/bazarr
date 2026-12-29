# coding=utf-8
"""The ``sync_check`` tool: the sync engines measure a subtitle, and nothing is changed or remembered."""

from __future__ import annotations

import base64
import contextlib
import json
import shutil
import subprocess
from threading import Event
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from app.config import settings
from app.database import (
    Base,
    TableHistory,
    TableHistoryMovie,
    TableSubsyncEngineFailure,
)
from app.jobs_queue import JobCancelled, jobs_queue
from provider_hub import host_ops
from provider_hub.runtime.errors import HostCallError
from subtitles.tools import sync_check
from subtitles.tools.subsync_engines import (
    MissingSyncEngineError,
    SyncEngineDeclinedError,
)
from subtitles.tools.subsyncer import SubSyncer

from media_source_helpers import make_engine

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHello.\n"
SYNCED = b"1\n00:00:05,000 --> 00:00:06,000\nHello.\n"
MEASURED = {
    "offset_seconds": 4.0,
    "framerate_scale_factor": 1.0,
    "p90_offset_seconds": 4.1,
    "quality_of_fit": 0.9,
}


on_both_databases = pytest.mark.parametrize(
    "db", ["sqlite", "postgresql"], indirect=True
)


@pytest.fixture
def db(request, tmp_path, monkeypatch):
    engine, cleanup = make_engine(getattr(request, "param", "sqlite"), tmp_path)
    Base.metadata.create_all(engine)
    session = sa.orm.scoped_session(sa.orm.sessionmaker(bind=engine))
    monkeypatch.setattr("app.database.database", session)
    try:
        yield session
    finally:
        session.remove()
        cleanup()


@pytest.fixture
def engines(monkeypatch):
    """Stand-ins for the engines: each writes its output, then returns or raises what the test wants."""
    answers = {
        "ffsubsync": dict(MEASURED),
        "alass": dict(MEASURED),
        "autosubsync": dict(MEASURED),
    }
    ran = []

    def run(engine, output_path):
        ran.append(engine)
        answer = answers[engine]
        if isinstance(answer, Exception):
            raise answer
        output_path.write_bytes(SYNCED)
        return answer

    monkeypatch.setattr(
        SubSyncer,
        "_run_ffsubsync_engine",
        lambda self, output_path, **kwargs: run("ffsubsync", output_path),
    )
    monkeypatch.setattr(
        SubSyncer,
        "_run_external_engine",
        lambda self, engine, output_path, **kwargs: run(engine, output_path),
    )
    monkeypatch.setattr("subtitles.tools.subsyncer.usable_sync_engines", list)
    return SimpleNamespace(answers=answers, ran=ran)


@pytest.fixture
def media(tmp_path, monkeypatch):
    video = tmp_path / "film.mkv"
    video.write_bytes(b"video")
    target = SimpleNamespace(
        media_type="movie", item_id=1, arr_instance_id=None, video_path=str(video)
    )
    monkeypatch.setattr(host_ops, "resolve_media_target", lambda raw: target)
    return target


def _run_tool(tool, **payload):
    return host_ops.host_subtitles_call(
        {
            "op": "run_tool",
            "tool": tool,
            "target": {"media_type": "movie", "id": 1},
            "language": "en",
            "format": "srt",
            "content_b64": base64.b64encode(SRT).decode("ascii"),
            **payload,
        },
        timeout=30.0,
    )


def _rows(db):
    return [
        db.execute(sa.select(sa.func.count()).select_from(table)).scalar_one()
        for table in (TableHistory, TableHistoryMovie, TableSubsyncEngineFailure)
    ]


class TestCheckSync:
    def _check(self, tmp_path, **kwargs):
        video = tmp_path / "film.mkv"
        video.write_bytes(b"video")
        subtitle = tmp_path / "copy.en.srt"
        subtitle.write_bytes(SRT)
        found = sync_check.check_sync(str(video), str(subtitle), **kwargs)
        assert subtitle.read_bytes() == SRT
        return found

    def test_every_engine_asked_gives_its_own_measurement(self, tmp_path, engines):
        engines.answers["alass"]["offset_seconds"] = -2.5
        found = self._check(tmp_path, engines=["ffsubsync", "alass"])
        assert found == [
            {"engine": "ffsubsync", "status": "success", "reason": None, **MEASURED},
            {
                "engine": "alass",
                "status": "success",
                "reason": None,
                **MEASURED,
                "offset_seconds": -2.5,
            },
        ]

    def test_without_a_choice_the_users_engines_run(
        self, tmp_path, engines, monkeypatch
    ):
        monkeypatch.setattr(settings.subsync, "enabled_engines", ["alass"])
        assert [item["engine"] for item in self._check(tmp_path)] == ["alass"]

    @on_both_databases
    def test_nothing_is_remembered(self, tmp_path, engines, db):
        engines.answers["alass"] = RuntimeError("crashed")
        self._check(tmp_path, engines=["ffsubsync", "alass"])
        assert _rows(db) == [0, 0, 0]
        assert [path.name for path in tmp_path.glob("*.srt")] == ["copy.en.srt"]

    def test_an_offset_above_the_users_maximum_is_still_reported(
        self, tmp_path, engines, monkeypatch
    ):
        monkeypatch.setattr(settings.subsync, "max_offset_seconds", 60)
        engines.answers["ffsubsync"].update(
            offset_seconds=300.0, p90_offset_seconds=300.0
        )
        (found,) = self._check(tmp_path, engines=["ffsubsync"])
        assert (found["status"], found["offset_seconds"]) == ("success", 300.0)

    @pytest.mark.parametrize("chosen", [True, False])
    def test_the_users_frame_rate_settings_apply(
        self, tmp_path, monkeypatch, engines, chosen
    ):
        seen = {}

        def run(self, output_path, **kwargs):
            seen.update(kwargs)
            output_path.write_bytes(SYNCED)
            return dict(MEASURED)

        monkeypatch.setattr(SubSyncer, "_run_ffsubsync_engine", run)
        monkeypatch.setattr(settings.subsync, "no_fix_framerate", chosen)
        monkeypatch.setattr(settings.subsync, "gss", chosen)
        self._check(tmp_path, engines=["ffsubsync"])
        assert (seen["no_fix_framerate"], seen["gss"]) == (chosen, chosen)

    @pytest.mark.parametrize(
        ("error", "status", "reason"),
        [
            (RuntimeError("/private/path crashed"), "failed", "engine_failed"),
            (SyncEngineDeclinedError("alass", "no"), "failed", "engine_declined"),
            (MissingSyncEngineError("alass", "no"), "skipped", "missing_engine"),
        ],
    )
    def test_each_way_of_not_measuring_keeps_its_reason(
        self, tmp_path, engines, error, status, reason
    ):
        engines.answers["alass"] = error
        (found,) = self._check(tmp_path, engines=["alass"])
        assert (found["status"], found["reason"]) == (status, reason)
        assert found["offset_seconds"] is None
        assert "/private/path" not in json.dumps(found)

    def test_an_engine_that_cannot_tell_is_no_log_noise(
        self, tmp_path, engines, caplog
    ):
        engines.answers["alass"] = SyncEngineDeclinedError("alass", "no")
        engines.answers["autosubsync"] = RuntimeError("crashed")
        with caplog.at_level("INFO"):
            self._check(tmp_path, engines=["alass"])
            assert caplog.records == []
            self._check(tmp_path, engines=["autosubsync"])
        assert [r.getMessage().split(" for ")[0] for r in caplog.records] == [
            "BAZARR autosubsync sync engine failed"
        ]

    def test_a_number_that_is_none_is_null(self, tmp_path, engines):
        engines.answers["ffsubsync"] = {
            "offset_seconds": float("nan"),
            "quality_of_fit": "good",
        }
        (found,) = self._check(tmp_path, engines=["ffsubsync"])
        assert {found[key] for key in MEASURED} == {None}
        json.dumps(found, allow_nan=False)

    def test_an_unknown_engine_is_refused(self, tmp_path, engines):
        for wrong in (["ffsubsync", "magic"], [], "ffsubsync", [1]):
            with pytest.raises(ValueError, match="engines"):
                self._check(tmp_path, engines=wrong)
        assert engines.ran == []

    def test_it_waits_for_the_sync_slot(self, tmp_path, engines, monkeypatch):
        held = []

        @contextlib.contextmanager
        def slot(**kwargs):
            held.append(kwargs)
            assert engines.ran == []
            yield

        monkeypatch.setattr(jobs_queue, "sync_execution_slot", slot)
        self._check(tmp_path, engines=["ffsubsync"], job_id=7)
        assert held == [{"job_id": 7, "cancel": None}]

    def test_an_abandoned_request_starts_no_other_engine(
        self, tmp_path, engines, monkeypatch
    ):
        cancel = Event()
        first = SubSyncer._run_ffsubsync_engine

        def run(self, output_path, **kwargs):
            cancel.set()
            return first(self, output_path, **kwargs)

        monkeypatch.setattr(SubSyncer, "_run_ffsubsync_engine", run)
        with pytest.raises(JobCancelled):
            self._check(tmp_path, engines=["ffsubsync", "autosubsync"], cancel=cancel)
        assert engines.ran == ["ffsubsync"]

    def test_the_running_engine_can_see_the_request_was_abandoned(
        self, tmp_path, engines, monkeypatch
    ):
        cancel, seen = Event(), []
        first = SubSyncer._run_ffsubsync_engine

        def run(self, output_path, **kwargs):
            seen.append(self.cancel)
            return first(self, output_path, **kwargs)

        monkeypatch.setattr(SubSyncer, "_run_ffsubsync_engine", run)
        self._check(tmp_path, engines=["ffsubsync"], cancel=cancel)
        assert seen == [cancel]


class TestHostTool:
    def test_the_reply_holds_measurements_and_no_subtitle(self, engines, media):
        reply = _run_tool("sync_check", params={"engines": ["ffsubsync"]})
        assert reply == {
            "engines": [
                {"engine": "ffsubsync", "status": "success", "reason": None, **MEASURED}
            ]
        }

    @pytest.mark.parametrize("wrong", [["magic"], [], "ffsubsync"])
    def test_an_unknown_engine_is_an_error(self, engines, media, wrong):
        with pytest.raises(HostCallError) as error:
            _run_tool("sync_check", params={"engines": wrong})
        assert error.value.code == "invalid"

    def test_a_forced_subtitle_is_refused(self, engines, media):
        with pytest.raises(HostCallError) as error:
            _run_tool("sync_check", forced=True)
        assert error.value.code == "unsupported"
        assert engines.ran == []

    def test_a_cancelled_check_says_so(self, engines, media, monkeypatch):
        def stop(*_args, **_kwargs):
            raise JobCancelled

        monkeypatch.setattr(sync_check, "check_sync", stop)
        with pytest.raises(HostCallError) as error:
            _run_tool("sync_check")
        assert error.value.code == "cancelled"

    def test_a_missing_video_is_an_error(self, engines, media):
        media.video_path += ".gone"
        with pytest.raises(HostCallError) as error:
            _run_tool("sync_check")
        assert error.value.code == "not_found"

    @on_both_databases
    @pytest.mark.parametrize("output_mode", ["overwrite", "keep_all"])
    def test_sync_returns_the_synced_text_whatever_the_output_setting(
        self, db, engines, media, monkeypatch, output_mode
    ):
        monkeypatch.setattr(settings.subsync, "output_mode", output_mode)
        monkeypatch.setattr(settings.subsync, "enabled_engines", ["ffsubsync"])
        reply = _run_tool("sync")
        assert base64.b64decode(reply["content_b64"]) == SYNCED
        assert reply["synced"] is True

    @on_both_databases
    def test_sync_says_when_nothing_was_synced(self, db, engines, media, monkeypatch):
        monkeypatch.setattr(settings.subsync, "enabled_engines", ["ffsubsync"])
        engines.answers["ffsubsync"] = SyncEngineDeclinedError("ffsubsync", "no")
        reply = _run_tool("sync")
        assert base64.b64decode(reply["content_b64"]) == SRT
        assert reply["synced"] is False

    def test_plugins_can_see_that_the_host_has_it(self):
        assert (
            "sync_check"
            in host_ops.host_plugins_call({"op": "catalog"}, timeout=5.0)[
                "builtin_tools"
            ]
        )


class TestDuration:
    @pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
    def test_it_is_the_length_of_the_video(self, tmp_path):
        video = tmp_path / "film.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=s=16x16:r=5:d=3",
                str(video),
            ],
            check=True,
        )
        assert host_ops._duration_seconds(str(video)) == pytest.approx(3.0, abs=0.3)

    def test_a_file_that_is_no_video_has_none(self, tmp_path):
        broken = tmp_path / "film.mkv"
        broken.write_bytes(b"no video")
        assert host_ops._duration_seconds(str(broken)) is None
        assert host_ops._duration_seconds(None) is None

    def test_only_get_item_reads_it(self, db, media, monkeypatch):
        monkeypatch.setattr(host_ops, "database", db, raising=False)
        probed = []
        monkeypatch.setattr(
            host_ops, "_duration_seconds", lambda path: probed.append(path) or 90.5
        )
        monkeypatch.setattr(host_ops, "_serialize_target", lambda rt: {"title": "Film"})
        reply = host_ops.host_media_call(
            {"op": "get_item", "target": {"media_type": "movie", "id": 1}}, timeout=5.0
        )
        assert reply == {"item": {"title": "Film", "duration_seconds": 90.5}}
        host_ops.host_media_call(
            {"op": "list_items", "media_types": ["movie"]}, timeout=5.0
        )
        assert probed == [media.video_path]
