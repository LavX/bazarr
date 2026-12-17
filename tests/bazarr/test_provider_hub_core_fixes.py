"""Unit tests for Provider Hub protocol, pool dedup, captcha cooldown, translator utils, Lingarr, and jobs queue snapshots."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import struct
import sys
import threading
import time
from types import SimpleNamespace
import zlib

from deep_translator.exceptions import RequestError, TooManyRequests
import pytest
import rarfile
import requests
from subliminal.video import Episode, Movie
from subzero.language import Language

from app.jobs_queue import Job, JobsQueue
from provider_hub import captcha, protocol
from subliminal_patch import core, pitcher
from subliminal_patch.exceptions import SubtitleCandidateRejected
from subliminal_patch.subtitle import Subtitle
from subtitles.tools.translate.core import translator_utils
from subtitles.tools.translate.services import lingarr_translator


def _hub_candidate(worker_id: str = "sub-1", provider: str = "fixture"):
    return protocol.candidate_from_worker(
        provider,
        {
            "id": worker_id,
            "provider": provider,
            "language": {"alpha3": "eng"},
            "provider_payload": {"id": worker_id},
        },
    )


def _stored_rar4_bytes(member_name: str, content: bytes) -> bytes:
    """Build a minimal RAR4 stored archive for exercising real rarfile parsing."""

    def block(block_type: int, flags: int, body: bytes) -> bytes:
        header = struct.pack("<BHH", block_type, flags, 7 + len(body)) + body
        return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header

    encoded = member_name.encode("ascii")
    file_crc = zlib.crc32(content) & 0xFFFF
    body = (
        struct.pack(
            "<IIBIHBBI",
            len(content),
            len(content),
            3,
            file_crc,
            0,
            20,
            0x30,
            len(encoded),
        )
        + b"\x00\x00\x00\x00"
        + encoded
    )
    return (
        b"Rar!\x1a\x07\x00"
        + block(0x73, 0, b"\x00" * 6)
        + block(0x74, 0x8000, body)
        + content
        + block(0x7B, 0x4000, b"")
    )


class TestVideoPayloadAlternativeTitles:
    def test_movie_serializes_alternative_titles(self):
        movie = Movie(
            name="/media/The.Matrix.1999.mkv",
            title="The Matrix",
            year=1999,
            alternative_titles=["Matrix", "Hei Ke Di Guo"],
        )

        payload = protocol.video_to_payload(movie)

        assert payload["kind"] == "movie"
        assert payload["title"] == "The Matrix"
        assert payload["alternative_titles"] == ["Matrix", "Hei Ke Di Guo"]
        assert payload["alternative_series"] == []
        assert json.loads(json.dumps(payload))["alternative_titles"] == [
            "Matrix",
            "Hei Ke Di Guo",
        ]

    def test_episode_serializes_alternative_series(self):
        episode = Episode(
            name="/media/Show.S02E09.mkv",
            series="The Eminence in Shadow",
            season=2,
            episode=9,
            alternative_series=[
                "Kage no Jitsuryokusha ni Naritakute!",
                "Ying Zhi Shi Li Zhe",
            ],
        )

        payload = protocol.video_to_payload(episode)

        assert payload["kind"] == "episode"
        assert payload["series"] == "The Eminence in Shadow"
        assert payload["alternative_series"] == [
            "Kage no Jitsuryokusha ni Naritakute!",
            "Ying Zhi Shi Li Zhe",
        ]
        assert payload["alternative_titles"] == []

    def test_missing_or_none_alternative_fields_default_to_empty_lists(self):
        stub = SimpleNamespace(
            name="/media/clip.mkv",
            title="Clip",
            alternative_titles=None,
            alternative_series=None,
        )

        payload = protocol.video_to_payload(stub)

        assert payload["alternative_titles"] == []
        assert payload["alternative_series"] == []


class TestCorruptRarRejection:
    @pytest.mark.parametrize(
        "exc",
        [
            rarfile.BadRarFile("corrupt rar header"),
            rarfile.NeedFirstVolume("need first volume", 2),
            rarfile.RarCannotExec("unrar missing"),
        ],
    )
    def test_corrupt_rar_open_error_raises_candidate_rejected(self, monkeypatch, exc):
        raw_rar = b"Rar!\x1a\x07\x00" + b"\xff" * 24

        def fail_open(stream):
            raise exc

        monkeypatch.setattr(rarfile, "RarFile", fail_open)
        candidate = _hub_candidate("corrupt-rar-open")

        with pytest.raises(
            SubtitleCandidateRejected, match="Unreadable or corrupt subtitle archive"
        ):
            protocol.worker_download_to_content(
                candidate,
                {"archive_b64": base64.b64encode(raw_rar).decode("ascii")},
            )

    def test_corrupt_rar_bytes_with_empty_toc_rejected_as_candidate(self):
        raw_rar = b"Rar!\x1a\x07\x00" + b"\xff" * 24
        candidate = _hub_candidate("corrupt-rar-empty")

        with pytest.raises(SubtitleCandidateRejected):
            protocol.worker_download_to_content(
                candidate,
                {"archive_b64": base64.b64encode(raw_rar).decode("ascii")},
            )

    def test_rar_read_error_raises_candidate_rejected_without_throttling_provider(
        self, monkeypatch
    ):
        raw_rar = _stored_rar4_bytes(
            "Show.S01E01.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"
        )
        payload = {"archive_b64": base64.b64encode(raw_rar).decode("ascii")}

        def fail_read(self, name):
            raise rarfile.RarCRCError(f"CRC mismatch for {name}")

        monkeypatch.setattr(rarfile.RarFile, "read", fail_read)

        throttled = []

        class StubProvider:
            hub_proxy = True

            def initialize(self):
                pass

            def terminate(self):
                pass

            def download_subtitle(self, subtitle):
                protocol.worker_download_to_content(subtitle, payload)

        monkeypatch.setattr(core, "provider_registry", {"fixture": StubProvider})
        pool = core.SZProviderPool(
            ["fixture"],
            {},
            throttle_callback=lambda *a, **kw: throttled.append(a),
        )

        result = pool.download_subtitle(_hub_candidate("corrupt-rar-read"))

        assert result is False
        assert throttled == []
        assert "fixture" not in pool.discarded_providers

    def test_archive_rejection_handles_unreadable_namelist(self):
        class BrokenArchive:
            def namelist(self):
                raise rarfile.BadRarFile("broken header")

        rejection = protocol._archive_rejection(
            _hub_candidate("broken-namelist"),
            BrokenArchive(),
            "Unreadable or corrupt subtitle archive",
        )

        assert isinstance(rejection, SubtitleCandidateRejected)
        assert "members=[]" in str(rejection)


class TestMultiVariantSubtitleDedup:
    def test_distinct_language_variants_with_same_id_are_preserved(self, monkeypatch):
        class StubSub(Subtitle):
            provider_name = "zimuku"

            def __init__(self, sub_id: str, language: Language):
                super().__init__(language, sub_id)
                self.release_info = "Film.2024.1080p"

            def get_matches(self, video):
                return set()

        class StubProvider:
            languages = {
                Language("zho", "CN"),
                Language("zho", "TW"),
                Language("eng"),
                Language("eng", hi=True),
                Language("eng", forced=True),
            }
            video_types = (Movie,)

            @classmethod
            def check(cls, video):
                return True

            def initialize(self):
                pass

            def terminate(self):
                pass

            def list_subtitles(self, video, languages):
                return [
                    StubSub("archive-42", Language("zho", "CN")),
                    StubSub("archive-42", Language("zho", "TW")),
                    StubSub("archive-42", Language("zho", "CN")),
                    StubSub("archive-99", Language("eng")),
                    StubSub("archive-99", Language("eng", hi=True)),
                    StubSub("archive-99", Language("eng", forced=True)),
                ]

        monkeypatch.setattr(core, "provider_registry", {"zimuku": StubProvider})
        pool = core.SZProviderPool(providers=["zimuku"])
        video = Movie(name="/media/Film.2024.mkv", title="Film", year=2024)
        languages = {
            Language("zho", "CN"),
            Language("zho", "TW"),
            Language("eng"),
            Language("eng", hi=True),
            Language("eng", forced=True),
        }

        results = pool.list_subtitles_provider("zimuku", video, languages)

        assert [(sub.id, sub.language) for sub in results] == [
            ("archive-42", Language("zho", "CN")),
            ("archive-42", Language("zho", "TW")),
            ("archive-99", Language("eng")),
            ("archive-99", Language("eng", hi=True)),
            ("archive-99", Language("eng", forced=True)),
        ]


class TestPitcherSolveCooldown:
    def test_solve_cooldown_blocks_until_expiry_and_clears_on_success(self):
        now = [1000.0]
        cooldown = pitcher.SolveCooldown(
            pitcher.PITCHER_COOLDOWN_SECONDS, clock=lambda: now[0]
        )

        assert pitcher.PITCHER_COOLDOWN_SECONDS == 15 * 60
        assert cooldown.is_available() is True

        cooldown.report_failure()
        assert cooldown.is_available() is False

        now[0] += 15 * 60 - 1
        assert cooldown.is_available() is False

        now[0] += 1
        assert cooldown.is_available() is True

        cooldown.report_failure()
        assert cooldown.is_available() is False
        cooldown.report_success()
        assert cooldown.is_available() is True

    def test_get_solve_cooldown_shares_instance_by_name(self, monkeypatch):
        monkeypatch.setattr(pitcher, "_solve_cooldowns", {})

        first = pitcher.get_solve_cooldown("TestPitcherA")
        second = pitcher.get_solve_cooldown("TestPitcherA")
        other = pitcher.get_solve_cooldown("TestPitcherB")

        assert first is second
        assert first is not other

    def test_pitcher_throw_pauses_after_failure_and_skips_vendor_calls(
        self, monkeypatch
    ):
        monkeypatch.setattr(pitcher, "_solve_cooldowns", {})
        calls = []

        class FailingPitcher(pitcher.Pitcher):
            name = "UnitTestPitcher"

            def _throw(self):
                calls.append("called")
                return None

        first = FailingPitcher(
            "site-a", "https://example.test", "site-key", client_key="key"
        )
        second = FailingPitcher(
            "site-b", "https://example.test", "site-key", client_key="key"
        )

        assert first.throw() is None
        assert second.throw() is None
        assert len(calls) == 1

    def test_pitcher_throw_triggers_cooldown_on_exception_but_not_cancel(
        self, monkeypatch
    ):
        monkeypatch.setattr(pitcher, "_solve_cooldowns", {})
        calls = []

        class CancelledPitcher(pitcher.Pitcher):
            name = "CancelablePitcher"

            def _throw(self):
                calls.append("cancelled")
                raise pitcher.CaptchaCancelled()

        cancelled_instance = CancelledPitcher(
            "site", "https://example.test", "site-key", client_key="key"
        )
        with pytest.raises(pitcher.CaptchaCancelled):
            cancelled_instance.throw()
        assert pitcher.get_solve_cooldown("CancelablePitcher").is_available() is True

        class ExplodingPitcher(pitcher.Pitcher):
            name = "ExplodingPitcher"

            def _throw(self):
                calls.append("boom")
                raise RuntimeError("vendor error")

        exploding = ExplodingPitcher(
            "site", "https://example.test", "site-key", client_key="key"
        )
        with pytest.raises(RuntimeError, match="vendor error"):
            exploding.throw()
        assert pitcher.get_solve_cooldown("ExplodingPitcher").is_available() is False
        assert exploding.throw() is None
        assert calls == ["cancelled", "boom"]

    def test_provider_hub_captcha_respects_shared_pitcher_cooldown(self, monkeypatch):
        monkeypatch.setattr(pitcher, "_solve_cooldowns", {})
        tasks_created = []

        class FailingSession:
            def post(self, url, data=None, timeout=None):
                tasks_created.append(url)
                return SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {"status": 0, "request": "ERROR_ZERO_BALANCE"},
                )

        monkeypatch.setattr(pitcher.requests, "Session", FailingSession)
        settings_stub = SimpleNamespace(
            general=SimpleNamespace(anti_captcha_provider="2captcha"),
            twocaptcha=SimpleNamespace(twocaptcha_key="fake-key"),
        )
        req = {
            "type": "recaptcha",
            "site_key": "site-key",
            "site_url": "https://example.test/page",
        }

        with pytest.raises(captcha.CaptchaCallError) as first_err:
            captcha.solve_call(req, 10, settings=settings_stub)
        with pytest.raises(captcha.CaptchaCallError) as second_err:
            captcha.solve_call(req, 10, settings=settings_stub)

        assert first_err.value.code == "failed"
        assert second_err.value.code == "failed"
        assert len(tasks_created) == 1


class TestTranslatorUtilsFixes:
    def test_convert_language_codes_resolves_spl_as_custom_spanish_latino(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            translator_utils,
            "alpha3_from_alpha2",
            lambda code: {"ea": "spl", "pb": "pob", "zt": "zht", "fr": "fra"}.get(
                code, code
            ),
        )

        lang_obj, orig = translator_utils.convert_language_codes("ea")
        assert lang_obj == Language("spa", "MX")
        assert lang_obj.alpha3 == "spa"
        assert orig == "ea"

        lang_direct, orig_direct = translator_utils.convert_language_codes(
            "spl", forced=True, hi=True
        )
        assert lang_direct == Language("spa", "MX", forced=True, hi=True)
        assert orig_direct == "spl"

        std_lang, _ = translator_utils.convert_language_codes("fr")
        assert std_lang == Language("fra")

    @pytest.mark.parametrize(
        ("from_lang", "to_lang"),
        [("en", "en"), ("EN", "en"), (" fr ", "FR")],
    )
    def test_validate_translation_params_rejects_same_language(
        self, tmp_path, from_lang, to_lang
    ):
        srt_file = tmp_path / "sample.srt"
        srt_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

        with pytest.raises(ValueError, match="Source and target languages must differ"):
            translator_utils.validate_translation_params(
                str(tmp_path / "video.mkv"), str(srt_file), from_lang, to_lang
            )

    def test_validate_translation_params_accepts_distinct_languages(self, tmp_path):
        srt_file = tmp_path / "sample.srt"
        srt_file.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

        assert (
            translator_utils.validate_translation_params(
                str(tmp_path / "video.mkv"), str(srt_file), "en", "es"
            )
            is True
        )


class TestLingarrTranslatorFixes:
    @staticmethod
    def _service(
        tmp_path: Path,
        *,
        media_type: str = "episode",
        from_lang: str = "en",
        orig_to_lang: str = "ea",
        to_lang: str = "spl",
        sonarr_series_id: int | None = 101,
        sonarr_episode_id: int | None = 202,
        radarr_id: int | None = None,
    ):
        return lingarr_translator.LingarrTranslatorService(
            source_srt_file=str(tmp_path / "in.srt"),
            dest_srt_file=str(tmp_path / "out.srt"),
            lang_obj=Language("spa", "MX"),
            to_lang=to_lang,
            from_lang=from_lang,
            media_type=media_type,
            video_path=str(tmp_path / "video.mkv"),
            orig_to_lang=orig_to_lang,
            forced=False,
            hi=False,
            sonarr_series_id=sonarr_series_id,
            sonarr_episode_id=sonarr_episode_id,
            radarr_id=radarr_id,
        )

    def test_episode_payload_uses_sonarr_episode_id_and_ea_maps_to_es_mx(
        self, monkeypatch, tmp_path
    ):
        captured = []

        def fake_post(url, **kwargs):
            captured.append((url, kwargs["json"]))
            return SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: [{"position": 0, "line": "Hola"}],
            )

        monkeypatch.setattr(
            lingarr_translator, "request_target", lambda: ("http://lingarr.test", "")
        )
        monkeypatch.setattr(lingarr_translator, "get_title", lambda **kw: "Show S01E02")
        monkeypatch.setattr(lingarr_translator.requests, "post", fake_post)

        service = self._service(
            tmp_path,
            media_type="episode",
            orig_to_lang="ea",
            sonarr_series_id=101,
            sonarr_episode_id=202,
        )
        assert service.language_code_convert_dict["ea"] == "es-MX"

        result = service._translate_content(["Hello"], job_id=None)

        assert result == [{"position": 0, "line": "Hola"}]
        assert len(captured) == 1
        payload = captured[0][1]
        assert payload["mediaType"] == "Episode"
        assert payload["arrMediaId"] == 202
        assert payload["targetLanguage"] == "es-MX"

    def test_no_retry_on_read_timeout_or_server_5xx(self, monkeypatch, tmp_path):
        import retry.api as retry_api

        monkeypatch.setattr(retry_api.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(
            lingarr_translator, "request_target", lambda: ("http://lingarr.test", "")
        )
        monkeypatch.setattr(lingarr_translator, "get_title", lambda **kw: "Movie")
        monkeypatch.setattr(
            lingarr_translator.jobs_queue,
            "update_job_progress",
            lambda **kw: True,
        )

        timeout_calls = []

        def timeout_post(url, **kwargs):
            timeout_calls.append(url)
            raise requests.exceptions.ReadTimeout("timed out")

        monkeypatch.setattr(lingarr_translator.requests, "post", timeout_post)
        service = self._service(
            tmp_path, media_type="movie", orig_to_lang="fr", to_lang="fra", radarr_id=7
        )
        with pytest.raises(RequestError, match="Request timed out"):
            service._translate_content(["Hello"], job_id=1)
        assert len(timeout_calls) == 1

        server_error_calls = []

        def server_error_post(url, **kwargs):
            server_error_calls.append(url)
            return SimpleNamespace(status_code=502, text="bad gateway")

        monkeypatch.setattr(lingarr_translator.requests, "post", server_error_post)
        with pytest.raises(RequestError, match="Server error: 502"):
            service._translate_content(["Hello"], job_id=1)
        assert len(server_error_calls) == 1

    def test_retries_on_429_and_connection_error(self, monkeypatch, tmp_path):
        import retry.api as retry_api

        monkeypatch.setattr(retry_api.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(
            lingarr_translator, "request_target", lambda: ("http://lingarr.test", "")
        )
        monkeypatch.setattr(lingarr_translator, "get_title", lambda **kw: "Movie")
        monkeypatch.setattr(
            lingarr_translator.jobs_queue,
            "update_job_progress",
            lambda **kw: True,
        )

        attempts = []

        def flaky_post(url, **kwargs):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise requests.exceptions.ConnectionError("refused")
            if len(attempts) == 2:
                return SimpleNamespace(status_code=429, text="rate limited")
            return SimpleNamespace(
                status_code=200,
                text="",
                json=lambda: [{"position": 0, "line": "Bonjour"}],
            )

        monkeypatch.setattr(lingarr_translator.requests, "post", flaky_post)
        service = self._service(
            tmp_path, media_type="movie", orig_to_lang="fr", to_lang="fra", radarr_id=9
        )
        result = service._translate_content(["Hello"], job_id=1)

        assert result == [{"position": 0, "line": "Bonjour"}]
        assert len(attempts) == 3

        exhausted_calls = []

        def always_429(url, **kwargs):
            exhausted_calls.append(url)
            return SimpleNamespace(status_code=429, text="rate limited")

        monkeypatch.setattr(lingarr_translator.requests, "post", always_429)
        with pytest.raises(TooManyRequests):
            service._translate_content(["Hello"], job_id=1)
        assert len(exhausted_calls) == 5

        conn_progress_updates = []
        monkeypatch.setattr(
            lingarr_translator.jobs_queue,
            "update_job_progress",
            lambda **kw: conn_progress_updates.append(kw) or True,
        )
        conn_attempts = []

        def always_conn_error(url, **kwargs):
            conn_attempts.append(url)
            raise requests.exceptions.ConnectionError("refused")

        monkeypatch.setattr(lingarr_translator.requests, "post", always_conn_error)
        with pytest.raises(requests.exceptions.ConnectionError):
            service._translate_content(["Hello"], job_id=7)
        assert len(conn_attempts) == 5
        assert len(conn_progress_updates) == 5
        assert all(
            u["job_id"] == 7 and "Lingarr API error:" in u["progress_message"]
            for u in conn_progress_updates
        )


class TestJobsRunningQueueSnapshotIteration:
    def test_concurrent_mutations_do_not_raise_runtime_error(self, monkeypatch):
        queue = JobsQueue()
        monkeypatch.setattr("app.jobs_queue._job_event", lambda *a, **kw: None)

        switch_interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        errors: list[Exception] = []
        stop = threading.Event()

        def churn():
            index = 0
            while not stop.is_set():
                job = Job(job_id=50_000 + index, job_name="churn", module="m", func="f")
                queue.jobs_running_queue.append(job)
                extras = [
                    Job(job_id=60_000 + k, job_name="extra", module="m", func="f")
                    for k in range(25)
                ]
                for extra in extras:
                    queue.jobs_running_queue.append(extra)
                for _ in extras:
                    queue.jobs_running_queue.pop()
                queue.jobs_running_queue.remove(job)
                index += 1

        def probe():
            while not stop.is_set():
                try:
                    queue.update_job_progress(99_999, progress_value=1)
                    queue.update_job_progress_status(99_999, is_progress=True)
                    queue.cancel_running_job(99_999)
                except Exception as exc:  # pragma: no cover - regression failure path
                    errors.append(exc)

        threads = [threading.Thread(target=churn)] + [
            threading.Thread(target=probe) for _ in range(4)
        ]
        try:
            for thread in threads:
                thread.start()
            time.sleep(0.5)
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=5)
            sys.setswitchinterval(switch_interval)

        assert errors == []
