# coding=utf-8
"""Tests for non-UTF-8 source subtitle decoding (LavX/bazarr#1046) and translated subtitle scores (LavX/bazarr#1051)."""

from __future__ import annotations

from types import SimpleNamespace

import pysubs2
import pytest


JAPANESE_SRT = (
    "1\n"
    "00:00:01,000 --> 00:00:03,000\n"
    "こんにちは、世界！これはテストの字幕です。\n"
    "\n"
    "2\n"
    "00:00:04,000 --> 00:00:06,000\n"
    "日本語のエンコーディング検出を確認します。\n"
)

JAPANESE_HIRAGANA_SRT = "1\n00:00:01,000 --> 00:00:03,000\nこんにちはあいうえお\n"

FRENCH_SHORT_SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\nC'est l'été à Paris, café et élève.\n"
)

FRENCH_LONG_SRT = "".join(
    f"{i}\n00:00:{i % 60:02d},000 --> 00:00:{i % 60:02d},500\n"
    "Où sont passés les éléphants français ? Ça m'étonne, résumé d'été.\n\n"
    for i in range(1, 101)
)


# ---------------------------------------------------------------------------
# LavX/bazarr#1046: Non-UTF-8 source subtitle decoding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, encoding, language",
    [
        (JAPANESE_SRT, "utf-8", "ja"),
        (JAPANESE_SRT, "utf-8-sig", "ja"),
        (JAPANESE_SRT, "shift_jis", "ja"),
        (JAPANESE_SRT, "cp932", "ja"),
        (JAPANESE_SRT, "euc_jp", "ja"),
        (JAPANESE_HIRAGANA_SRT, "euc_jp", "ja"),
        (JAPANESE_SRT, "shift_jis", "jpn"),
        (JAPANESE_SRT, "euc_jp", "ja:hi"),
        (FRENCH_SHORT_SRT, "cp1252", "fr"),
        (FRENCH_LONG_SRT, "cp1252", "fr"),
        (FRENCH_SHORT_SRT, "cp1252", "fra"),
        (FRENCH_SHORT_SRT, "cp1252", "fr:forced"),
        (JAPANESE_SRT, "utf-16", "ja"),
        (JAPANESE_SRT, "utf-16-le", "ja"),
        (JAPANESE_SRT, "utf-16-be", "ja"),
        (FRENCH_SHORT_SRT, "utf-16-le", "fr"),
        (FRENCH_SHORT_SRT, "utf-16-be", "fr"),
        (JAPANESE_SRT, "shift_jis", None),
        (JAPANESE_SRT, "euc_jp", "und"),
        (JAPANESE_SRT, "utf-16-le", None),
    ],
)
def test_decode_subtitle_bytes_handles_non_utf8_cleanly(text, encoding, language):
    from subtitles.encoding import decode_subtitle_bytes

    raw = text.encode(encoding)
    decoded, detected = decode_subtitle_bytes(raw, language=language)
    assert decoded == text
    assert detected


def test_decode_subtitle_bytes_handles_bomless_ascii_utf16():
    from subtitles.encoding import decode_subtitle_bytes

    ascii_srt = "1\n00:00:01,000 --> 00:00:03,000\nHello world\n"
    for enc in ("utf-16-le", "utf-16-be"):
        decoded, detected = decode_subtitle_bytes(ascii_srt.encode(enc), language="en")
        assert decoded == ascii_srt
        assert detected == enc


def test_decode_subtitle_bytes_handles_custom_and_invalid_languages():
    from subtitles.encoding import decode_subtitle_bytes

    portuguese = "1\n00:00:01,000 --> 00:00:03,000\nNão é possível, coração!\n"
    decoded, _ = decode_subtitle_bytes(portuguese.encode("cp1252"), language="pb")
    assert decoded == portuguese

    # Unknown/invalid language token falls back to charset_normalizer without crashing.
    decoded_unknown, _ = decode_subtitle_bytes(
        JAPANESE_SRT.encode("shift_jis"), language="not-a-real-lang"
    )
    assert decoded_unknown == JAPANESE_SRT


@pytest.mark.parametrize(
    "text, encoding, from_lang, expected_first_line",
    [
        (JAPANESE_SRT, "shift_jis", "ja", "こんにちは、世界！これはテストの字幕です。"),
        (JAPANESE_SRT, "euc_jp", "ja", "こんにちは、世界！これはテストの字幕です。"),
        (JAPANESE_HIRAGANA_SRT, "euc_jp", "ja", "こんにちはあいうえお"),
        (FRENCH_SHORT_SRT, "cp1252", "fr", "C'est l'été à Paris, café et élève."),
        (JAPANESE_SRT, "utf-16", "ja", "こんにちは、世界！これはテストの字幕です。"),
        (JAPANESE_SRT, "utf-16-le", "ja", "こんにちは、世界！これはテストの字幕です。"),
        (JAPANESE_SRT, "utf-16-be", "ja", "こんにちは、世界！これはテストの字幕です。"),
        (
            "1\n00:00:01,000 --> 00:00:03,000\nHello world\n",
            "utf-16-le",
            "en",
            "Hello world",
        ),
        (JAPANESE_SRT, "utf-8-sig", "ja", "こんにちは、世界！これはテストの字幕です。"),
        (JAPANESE_SRT, "utf-8", "ja", "こんにちは、世界！これはテストの字幕です。"),
    ],
)
def test_load_translation_input_decodes_external_non_utf8_subtitles(
    tmp_path, text, encoding, from_lang, expected_first_line
):
    from subtitles.tools.translate.core.translator_utils import load_translation_input

    sub_path = tmp_path / "episode.src.srt"
    sub_path.write_bytes(text.encode(encoding))
    translator = SimpleNamespace(
        source_srt_file=str(sub_path),
        video_path=str(tmp_path / "episode.mkv"),
        from_lang=from_lang,
    )

    subs = load_translation_input(translator, pysubs2.load)
    assert len(subs) >= 1
    assert subs[0].plaintext == expected_first_line


def test_load_translation_input_source_tool_branch_uses_language_hint(tmp_path):
    from subtitles.tools.translate.core.translator_utils import load_translation_input

    sub_path = tmp_path / "film.fr.srt"
    raw = FRENCH_SHORT_SRT.encode("cp1252")
    sub_path.write_bytes(raw)

    source_tool = SimpleNamespace(sidecar=SimpleNamespace(read=lambda: raw))
    translator = SimpleNamespace(
        source_srt_file=str(sub_path),
        video_path=str(tmp_path / "film.mkv"),
        from_lang="fr",
        source=None,
        source_tool=source_tool,
    )

    subs = load_translation_input(translator, pysubs2.load)
    assert len(subs) == 1
    assert subs[0].plaintext == "C'est l'été à Paris, café et élève."


def test_provider_support_load_pysubs2_decodes_non_utf8_with_language(tmp_path):
    from subtitles.tools.translate.provider_support import _load_pysubs2

    fr_path = tmp_path / "movie.fr.srt"
    fr_path.write_bytes(FRENCH_SHORT_SRT.encode("cp1252"))
    fr_subs = _load_pysubs2(str(fr_path), language="fr")
    assert fr_subs is not None
    assert fr_subs[0].plaintext == "C'est l'été à Paris, café et élève."

    jp_path = tmp_path / "anime.ja.srt"
    jp_path.write_bytes(JAPANESE_SRT.encode("shift_jis"))
    jp_subs = _load_pysubs2(str(jp_path), language="ja")
    assert jp_subs is not None
    assert jp_subs[0].plaintext == "こんにちは、世界！これはテストの字幕です。"

    utf16_path = tmp_path / "anime_utf16.ja.srt"
    utf16_path.write_bytes(JAPANESE_SRT.encode("utf-16-le"))
    utf16_subs = _load_pysubs2(str(utf16_path), language="ja")
    assert utf16_subs is not None
    assert utf16_subs[0].plaintext == "こんにちは、世界！これはテストの字幕です。"


# ---------------------------------------------------------------------------
# LavX/bazarr#1051: "Score of a translated subtitle" applied consistently
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "default_score, expected_episode, expected_movie",
    [
        (0, 0, 0),
        (50, 180, 90),
        (70, 252, 126),
        (85, 306, 153),
        (100, 360, 180),
    ],
)
def test_create_process_result_applies_default_score_accurately(
    monkeypatch, default_score, expected_episode, expected_movie
):
    from app.config import settings
    from subtitles.tools.translate.core.translator_utils import create_process_result

    monkeypatch.setattr(settings.translator, "default_score", default_score)

    ep = create_process_result(
        "translated",
        "/tv/show.mkv",
        "cs",
        False,
        False,
        "/tv/show.cs.srt",
        "episode",
    )
    mv = create_process_result(
        "translated",
        "/movies/film.mkv",
        "cs",
        False,
        False,
        "/movies/film.cs.srt",
        "movie",
    )
    src_ep = create_process_result(
        "translated",
        "/src/show.mkv",
        "cs",
        False,
        False,
        "/src/show.cs.srt",
        "episode",
        source=SimpleNamespace(kind="episode"),
    )
    src_mv = create_process_result(
        "translated",
        "/src/film.mkv",
        "cs",
        False,
        False,
        "/src/film.cs.srt",
        "movies",
        source=SimpleNamespace(kind="movie"),
    )

    assert ep.score == expected_episode
    assert mv.score == expected_movie
    assert src_ep.score == expected_episode
    assert src_mv.score == expected_movie


def test_translated_zero_score_keeps_score_out_of_for_history_and_upgrades(monkeypatch):
    from app.config import settings
    from media_sources import history as source_history
    from radarr import history as movie_history
    from sonarr import history as episode_history
    from subliminal_patch.score import MAX_SCORES
    from subtitles.tools.translate.core.translator_utils import create_process_result

    monkeypatch.setattr(settings.translator, "default_score", 0)

    captured = []
    writer = SimpleNamespace(
        execute=lambda stmt: captured.append(stmt.compile().params),
        commit=lambda: None,
    )
    monkeypatch.setattr(episode_history, "database", writer)
    monkeypatch.setattr(movie_history, "database", writer)
    monkeypatch.setattr(episode_history, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(movie_history, "event_stream", lambda **kwargs: None)

    ep_res = create_process_result(
        "translated",
        "/tv/show.mkv",
        "cs",
        False,
        False,
        "/tv/show.cs.srt",
        "episode",
    )
    mv_res = create_process_result(
        "translated",
        "/movies/film.mkv",
        "cs",
        False,
        False,
        "/movies/film.cs.srt",
        "movie",
    )

    episode_history.history_log(6, None, None, ep_res, arr_instance_id=1)
    movie_history.history_log_movie(6, None, mv_res, arr_instance_id=1)

    assert [row["score"] for row in captured] == [0, 0]
    assert [row["score_out_of"] for row in captured] == [
        MAX_SCORES["episode"],
        MAX_SCORES["movie"],
    ]

    source_inserts = []
    monkeypatch.setattr(source_history, "_owners", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(
        source_history.repository,
        "insert_history",
        lambda _target, **kwargs: source_inserts.append(kwargs),
    )
    ctx = SimpleNamespace(
        item_id=1,
        source_id=1,
        source_created_at=None,
        kind="movie",
        path="/src/film.mkv",
        title="Film",
        group_title=None,
        source_name="Local",
    )
    src_res = create_process_result(
        "translated",
        "/src/film.mkv",
        "cs",
        False,
        False,
        "/src/film.cs.srt",
        "movies",
        source=ctx,
    )
    source_history.history_log_source(6, ctx, src_res)
    assert source_inserts[0]["score"] == 0
    assert source_inserts[0]["score_out_of"] == MAX_SCORES["movie"]


def test_runtime_translator_service_records_configured_default_score(
    tmp_path, monkeypatch, languages_loaded
):
    from app.config import settings
    from subtitles.tools.translate.runtime import service
    from subtitles.tools.translate.runtime.dispatch import DispatchOutcome

    video = tmp_path / "film.mkv"
    video.write_bytes(b"v")
    source = tmp_path / "film.ja.srt"
    source.write_bytes(JAPANESE_SRT.encode("shift_jis"))
    dest = tmp_path / "film.cs.srt"

    monkeypatch.setattr(settings.translator, "default_score", 70)
    monkeypatch.setattr(settings.translator, "translator_info", False)
    monkeypatch.setattr(service, "publication_callback", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        service,
        "_media_context",
        lambda *args, **kwargs: {"type": "movie", "title": "Film"},
    )
    monkeypatch.setattr(service, "get_title", lambda *args, **kwargs: "Film")
    monkeypatch.setattr(
        service,
        "jobs_queue",
        SimpleNamespace(
            update_job_progress=lambda **kwargs: True,
            raise_if_cancelled=lambda job_id: None,
            matches_active_job=lambda *args, **kwargs: False,
        ),
    )

    logged = []
    monkeypatch.setattr(
        service, "history_log_movie", lambda **kwargs: logged.append(kwargs)
    )

    class _FakeDispatcher:
        def run(self, spec):
            assert spec.lines == [
                "こんにちは、世界！これはテストの字幕です。",
                "日本語のエンコーディング検出を確認します。",
            ]
            return DispatchOutcome(
                kind="lines",
                lines=["Ahoj svete!", "Testovani kodovani."],
                engine_name="AI Subtitle Translator",
            )

    svc = service.RuntimeTranslatorService(
        source_srt_file=str(source),
        dest_srt_file=str(dest),
        lang_obj=None,
        to_lang="ces",
        from_lang="ja",
        media_type="movie",
        video_path=str(video),
        orig_to_lang="cs",
        forced=False,
        hi=False,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=42,
        arr_instance_id=1,
        dispatcher=_FakeDispatcher(),
    )

    written = svc.translate(job_id=99)
    assert written == str(dest)
    assert dest.exists()
    assert len(logged) == 1
    assert logged[0]["action"] == 6
    assert logged[0]["result"].score == 126
