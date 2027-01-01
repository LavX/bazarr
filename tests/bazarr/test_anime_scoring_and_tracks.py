# coding=utf-8
"""Unit tests for anime track heuristics, profile preference storage, and generic metadata_refiner.v1 hook."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for p in (os.path.join(ROOT, "bazarr"), os.path.join(ROOT, "custom_libs")):
    if p not in sys.path:
        sys.path.insert(0, p)

from subtitles.anime_tracks import (  # noqa: E402
    check_anime_candidate_guard,
    classify_track_metadata,
    is_signs_only_content,
)
from subtitles.language_profiles import (  # noqa: E402
    encode_profile_storage_options,
    extract_profile_anime_prefs,
    split_stored_profile_options,
    validate_profile_anime_prefs,
    ProfilePluginOptionError,
)
from subtitles.refiners import registered as registered_refiners  # noqa: E402
from subtitles.refiners.plugin_metadata import (  # noqa: E402
    _apply_identifiers,
    _sanitize_identifiers,
    refine_from_plugins,
)


def _sample_signs_only_ass() -> str:
    header = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [
        f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i + 1:02d}.00,Signs,,0,0,0,,{{\\pos(320,120)}}Shop Sign {i}"
        for i in range(1, 25)
    ]
    return header + "\n".join(lines) + "\n"


def _sample_full_dialogue_ass() -> str:
    header = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [
        f"Dialogue: 0,0:01:{i % 60:02d}.00,0:01:{(i + 1) % 60:02d}.00,Default,,0,0,0,,Normal dialogue line {i}"
        for i in range(45)
    ]
    lines.append(
        "Dialogue: 0,0:00:05.00,0:00:08.00,Signs,,0,0,0,,{\\pos(100,50)}Episode Title"
    )
    return header + "\n".join(lines) + "\n"


def test_signs_and_dubtitle_metadata_heuristics_avoid_series_title_false_positives():
    assert classify_track_metadata(title="Signs & Songs")["is_signs_only"] is True
    assert classify_track_metadata(title="Signs/Songs")["is_signs_only"] is True
    assert classify_track_metadata(title="Forced Signs")["is_signs_only"] is True
    assert (
        classify_track_metadata(title="Signs & Songs", forced=True)["is_signs_only"]
        is False
    )

    assert classify_track_metadata(title="English (Dub)")["is_dubtitle"] is True
    assert (
        classify_track_metadata(filename="Show.S01E01.Dubtitles.srt")["is_dubtitle"]
        is True
    )
    assert classify_track_metadata(release_info="English Dub CC")["is_dubtitle"] is True

    # Normal dialogue track or ordinary titles must NOT false-positive.
    normal = classify_track_metadata(
        title="English (Full)", filename="Signs.2002.1080p.srt"
    )
    assert normal["is_signs_only"] is False
    assert normal["is_dubtitle"] is False
    song_movie = classify_track_metadata(
        title="English", filename="Song.of.the.Sea.2014.ass"
    )
    assert song_movie["is_signs_only"] is False
    assert song_movie["is_dubtitle"] is False


def test_signs_only_ass_content_heuristic_and_fail_open():
    assert (
        is_signs_only_content(_sample_signs_only_ass(), "ass", duration_seconds=1440)
        is True
    )
    assert (
        is_signs_only_content(_sample_full_dialogue_ass(), "ass", duration_seconds=1440)
        is False
    )
    # Short clip (< 5 min) fails open.
    assert (
        is_signs_only_content(_sample_signs_only_ass(), "ass", duration_seconds=90)
        is False
    )
    # Non-ASS format fails open.
    assert (
        is_signs_only_content(
            "1\n00:00:01,000 --> 00:00:02,000\nSign\n", "srt", duration_seconds=1440
        )
        is False
    )


def test_prefer_ass_prevents_srt_downgrade_unless_existing_ass_is_signs_only(tmp_path):
    full_ass_file = tmp_path / "ep01.en.ass"
    full_ass_file.write_text(_sample_full_dialogue_ass(), encoding="utf-8")
    signs_ass_file = tmp_path / "ep02.en.ass"
    signs_ass_file.write_text(_sample_signs_only_ass(), encoding="utf-8")

    srt_cand = SimpleNamespace(
        format="srt",
        filename="ep01.srt",
        release_info="[Release] Ep01",
        content=b"1\n00:00:01,000 --> 00:00:02,000\nHello\n",
        language=SimpleNamespace(forced=False),
    )
    ass_cand = SimpleNamespace(
        format="ass",
        filename="ep01.ass",
        release_info="[Release] Ep01",
        content=_sample_full_dialogue_ass().encode("utf-8"),
        language=SimpleNamespace(forced=False),
    )
    prefs = {
        "prefer_ass": True,
        "ignore_signs_only_tracks": True,
        "avoid_dubtitles": True,
    }

    # Plain .srt must NOT downgrade an existing full dialogue .ass track.
    assert (
        check_anime_candidate_guard(
            srt_cand,
            prefs,
            is_upgrade=True,
            existing_subtitle_path=str(full_ass_file),
            duration_seconds=1440,
        )
        == "prefer_ass_no_downgrade"
    )
    # Better .ass upgrading existing .ass is allowed.
    assert (
        check_anime_candidate_guard(
            ass_cand,
            prefs,
            is_upgrade=True,
            existing_subtitle_path=str(full_ass_file),
            duration_seconds=1440,
        )
        is None
    )
    # Existing signs-only .ass CAN be replaced by full dialogue .srt.
    assert (
        check_anime_candidate_guard(
            srt_cand,
            prefs,
            is_upgrade=True,
            existing_subtitle_path=str(signs_ass_file),
            duration_seconds=1440,
        )
        is None
    )
    # Signs-only .ass candidate is rejected when ignore_signs_only_tracks=True.
    signs_cand = SimpleNamespace(
        format="ass",
        filename="ep03.ass",
        release_info="[Release] Ep03",
        content=_sample_signs_only_ass().encode("utf-8"),
        language=SimpleNamespace(forced=False),
    )
    assert (
        check_anime_candidate_guard(
            signs_cand,
            prefs,
            is_upgrade=False,
            duration_seconds=1440,
        )
        == "signs_only_content"
    )


def test_zero_migration_profile_anime_prefs_storage_isolation():
    # Default profiles serialize to None when both plugin_options and anime prefs are empty/false.
    assert encode_profile_storage_options({}, {"prefer_ass": False}) is None

    # Encoded anime prefs never leak into plugin_options slot dictionary.
    raw = encode_profile_storage_options(
        {"fallback_pipeline": "plan_a"},
        {
            "prefer_ass": True,
            "ignore_signs_only_tracks": True,
            "avoid_dubtitles": False,
        },
    )
    assert raw is not None
    plugin_opts, anime_prefs = split_stored_profile_options(raw)
    assert plugin_opts == {"fallback_pipeline": "plan_a"}
    assert anime_prefs == {
        "prefer_ass": True,
        "ignore_signs_only_tracks": True,
        "avoid_dubtitles": False,
    }
    assert extract_profile_anime_prefs({"plugin_options": raw}) == anime_prefs

    # Non-boolean anime pref value raises ProfilePluginOptionError.
    try:
        validate_profile_anime_prefs({"prefer_ass": "yes"})
        assert False, "expected ProfilePluginOptionError"
    except ProfilePluginOptionError:
        pass


def test_generic_metadata_refiner_plugin_hook_runs_before_anidb_and_fails_open():
    keys = list(registered_refiners.keys())
    assert keys.index("plugin_metadata") < keys.index("anidb")

    # Sanitizer enforces strict allowlist & positive integer validation.
    clean = _sanitize_identifiers(
        {
            "series_anidb_id": 15449,
            "series_anidb_episode_id": 229901,
            "series_anidb_episode_no": 5,
            "series_anidb_season_episode_offset": 12,
            "absolute_episode": -3,
            "imdb_id": "tt1234567",
            "evil_field": "drop_me",
        }
    )
    assert clean == {
        "series_anidb_id": 15449,
        "series_anidb_episode_id": 229901,
        "series_anidb_episode_no": 5,
        "series_anidb_season_episode_offset": 12,
        "imdb_id": "tt1234567",
    }

    video = SimpleNamespace(
        original_path="/anime/ShowA/S02E05.mkv",
        series="ShowA",
        season=2,
        episode=5,
        series_anidb_id=None,
        series_tvdb_id=367147,
    )
    with (
        patch(
            "subtitles.refiners.plugin_metadata._active_metadata_refiner_plugins",
            return_value=[("broken_refiner", True), ("local_refiner", True)],
        ),
        patch(
            "subtitles.refiners.plugin_metadata._invoke_plugin_refiner",
            side_effect=[
                TimeoutError("timed out"),
                {
                    "ok": True,
                    "matched": True,
                    "identifiers": {
                        "series_anidb_id": 15449,
                        "series_anidb_episode_id": 229901,
                        "series_anidb_episode_no": 17,
                        "series_anidb_season_episode_offset": 0,
                        "absolute_episode": 17,
                        "ignored_extra": 999,
                    },
                },
            ],
        ),
    ):
        refine_from_plugins("/anime/ShowA/S02E05.mkv", video)

    assert video.series_anidb_id == 15449
    assert video.series_anidb_series_id == 15449
    assert video.series_anidb_episode_id == 229901
    assert video.series_anidb_episode_no == 17
    assert video.absolute_episode == 17
    assert not hasattr(video, "ignored_extra")
    # Existing series_tvdb_id was NOT overwritten.
    assert video.series_tvdb_id == 367147

    # Direct _apply_identifiers does not overwrite existing tvdb_id.
    _apply_identifiers(video, {"tvdb_id": 999999})
    assert video.series_tvdb_id == 367147


def test_invoke_plugin_refiner_uses_request_envelope_endpoint_hint_and_sdk_dispatch():
    from bazarr.provider_hub.sdk_dist.bazarr_plugin_sdk._worker_base import (
        standard_worker_methods,
    )
    from subtitles.refiners.plugin_metadata import (
        PLUGIN_REFINER_TIMEOUT_SECONDS,
        _invoke_plugin_refiner,
    )

    captured: dict[str, object] = {}
    fake_ctx = SimpleNamespace(page=SimpleNamespace(origin_field="server_url"))
    fake_cfg = {"server_url": "http://refiner.local:8111"}
    fake_secrets = {"api_key": "tok-123"}

    def fake_call_plugin(plugin_id, op, params, **kwargs):
        captured["plugin_id"] = plugin_id
        captured["op"] = op
        captured["params"] = params
        captured["kwargs"] = kwargs
        return {"ok": True, "matched": True, "identifiers": {"series_anidb_id": 42}}

    with (
        patch(
            "provider_hub.plugin_host.optional_context_config",
            return_value=(fake_ctx, fake_cfg, fake_secrets),
        ),
        patch(
            "provider_hub.plugin_host._secrets_for",
            return_value={"api_key": "tok-123"},
        ),
        patch(
            "provider_hub.plugin_host._origin_hint",
            return_value="http://refiner.local:8111",
        ),
        patch("provider_hub.plugin_host.call_plugin", side_effect=fake_call_plugin),
    ):
        res = _invoke_plugin_refiner(
            "local_refiner",
            {"media_type": "episode", "path": "/anime/ShowA/S01E01.mkv"},
            allow_network=True,
        )

    assert res == {"ok": True, "matched": True, "identifiers": {"series_anidb_id": 42}}
    assert captured["plugin_id"] == "local_refiner"
    assert captured["op"] == "run"
    params = captured["params"]
    assert isinstance(params, dict) and set(params.keys()) == {"request"}
    req_inner = params["request"]
    assert req_inner["op"] == "refine"
    assert req_inner["config"] == fake_cfg
    assert req_inner["media"]["path"] == "/anime/ShowA/S01E01.mkv"

    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["secrets"] == {"api_key": "tok-123"}
    assert kwargs["endpoint_hint"] == "http://refiner.local:8111"
    assert kwargs["timeout"] == PLUGIN_REFINER_TIMEOUT_SECONDS
    assert kwargs["network"] is True
    assert kwargs["allow_video_path_from_params"] is False

    # Verify compatibility with the live SDK MethodSpec for ExtensionPlugin.run.
    spec = standard_worker_methods("run")["run"]
    assert spec.params == ("request",)
    assert spec.embed_secrets_in == "request"
    assert all(p in params for p in spec.params)


def test_sanitize_identifiers_rejects_floats_and_episode_routes_series_ids():
    from subtitles.refiners.plugin_metadata import (
        _apply_identifiers,
        _sanitize_identifiers,
    )

    cleaned = _sanitize_identifiers(
        {
            "series_anidb_id": 123.75,
            "series_anidb_episode_id": 42.0,
            "series_anidb_season_episode_offset": -0.5,
            "tvdb_id": "367147",
            "tmdb_id": 99999,
            "imdb_id": "tt1234567",
            "absolute_episode": "12",
        }
    )
    assert "series_anidb_id" not in cleaned
    assert "series_anidb_episode_id" not in cleaned
    assert "series_anidb_season_episode_offset" not in cleaned
    assert cleaned["tvdb_id"] == 367147
    assert cleaned["tmdb_id"] == 99999
    assert cleaned["imdb_id"] == "tt1234567"
    assert cleaned["absolute_episode"] == 12

    # Episode: imdb_id and tmdb_id must go to series_imdb_id / series_tmdb_id, never episode ids.
    ep = SimpleNamespace(
        series="Frieren",
        episode=1,
        series_tvdb_id=None,
        series_tmdb_id=None,
        series_imdb_id=None,
        tmdb_id=None,
        imdb_id=None,
    )
    assert _apply_identifiers(ep, cleaned) is True
    assert ep.series_tvdb_id == 367147
    assert ep.series_tmdb_id == 99999
    assert ep.series_imdb_id == "tt1234567"
    assert ep.tmdb_id is None
    assert ep.imdb_id is None

    # Movie: imdb_id and tmdb_id go directly to video.imdb_id / video.tmdb_id.
    mv = SimpleNamespace(title="Your Name", tvdb_id=None, tmdb_id=None, imdb_id=None)
    assert _apply_identifiers(mv, cleaned) is True
    assert mv.tvdb_id == 367147
    assert mv.tmdb_id == 99999
    assert mv.imdb_id == "tt1234567"


def test_source_video_runs_plugin_metadata_for_movies_not_sports():
    from subtitles import utils as sub_utils

    called: list[str] = []

    def fake_plugin_refiner(path, video):
        called.append(f"{path}:{video.title}")

    fake_video = SimpleNamespace(title="Suzume", episode=None)
    movie_source = SimpleNamespace(
        kind="movie", title="Suzume", season=None, episode=None
    )
    sports_source = SimpleNamespace(
        kind="sports_event", title="GP", season=None, episode=None
    )

    with (
        patch.object(sub_utils, "parse_video", return_value=fake_video),
        patch("media_sources.refiner.refine_from_source"),
        patch.dict(
            sub_utils.registered_refiners,
            {"plugin_metadata": fake_plugin_refiner},
            clear=False,
        ),
    ):
        sub_utils._get_source_video(
            "/movies/Suzume.mkv", "Suzume", None, [], movie_source
        )
        sub_utils._get_source_video("/sports/GP.mkv", "GP", None, [], sports_source)

    assert called == ["/movies/Suzume.mkv:Suzume"]


def test_signs_only_content_and_no_downgrade_survive_original_format_false(tmp_path):
    from subzero.language import Language
    from subliminal_patch.subtitle import Subtitle
    from subtitles.anime_tracks import check_anime_candidate_guard

    ass_header = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Signs,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    signs_ass_bytes = (
        ass_header
        + "".join(
            f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i + 1:02d}.00,Signs,,0,0,0,,{{\\pos(320,240)}}Sign {i}\n"
            for i in range(1, 25)
        )
    ).encode("utf-8")

    full_ass_bytes = (
        ass_header
        + "".join(
            f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i + 1:02d}.00,Default,,0,0,0,,Dialogue line {i}\n"
            for i in range(1, 45)
        )
    ).encode("utf-8")

    # 1) original_format=False converts signs-only ASS -> SRT inside is_valid(),
    # yet check_anime_candidate_guard must still detect signs_only_content via _og_content/_og_format.
    signs_sub = Subtitle(
        Language("eng"),
        "s1",
        original_format=False,
        page_link="https://example.invalid/ep01.ass",
    )
    signs_sub.content = signs_ass_bytes
    assert signs_sub.is_valid() is True
    assert signs_sub.format == "srt"
    assert (
        check_anime_candidate_guard(
            signs_sub,
            {"ignore_signs_only_tracks": True},
            duration_seconds=1440,
            use_original_format=False,
        )
        == "signs_only_content"
    )

    # 2) original_format=False converts full ASS -> SRT: prefer_ass upgrade over existing full ASS
    # must reject with prefer_ass_no_downgrade even though filename/page_link ends with .ass.
    existing_ass = tmp_path / "ep01.en.ass"
    existing_ass.write_bytes(full_ass_bytes)

    converted_sub = Subtitle(
        Language("eng"),
        "s2",
        original_format=False,
        page_link="https://example.invalid/ep01.ass",
    )
    converted_sub.filename = "ep01.ass"
    converted_sub.release_info = "Show.S01E01.ass"
    converted_sub.content = full_ass_bytes
    assert converted_sub.is_valid() is True
    assert converted_sub.format == "srt"
    assert (
        check_anime_candidate_guard(
            converted_sub,
            {"prefer_ass": True},
            is_upgrade=True,
            existing_subtitle_path=str(existing_ass),
            duration_seconds=1440,
            use_original_format=False,
        )
        == "prefer_ass_no_downgrade"
    )

    # 3) original_format=True keeps ASS format intact -> upgrade allowed.
    preserved_sub = Subtitle(
        Language("eng"),
        "s3",
        original_format=True,
        page_link="https://example.invalid/ep01.ass",
    )
    preserved_sub.content = full_ass_bytes
    assert preserved_sub.is_valid() is True
    assert preserved_sub.format == "ass"
    assert (
        check_anime_candidate_guard(
            preserved_sub,
            {"prefer_ass": True},
            is_upgrade=True,
            existing_subtitle_path=str(existing_ass),
            duration_seconds=1440,
            use_original_format=True,
        )
        is None
    )


def test_candidate_guard_inside_selection_continues_to_next_candidate_and_waterfall():
    from subzero.language import Language
    from subliminal.video import Episode
    from subliminal_patch.core import SZProviderPool
    from subliminal_patch.core_persistent import download_best_subtitles
    from subliminal_patch.subtitle import Subtitle
    from subtitles.anime_tracks import check_anime_candidate_guard

    video = Episode(
        name="/anime/Frieren/Frieren.S01E01.mkv",
        series="Frieren",
        season=1,
        episodes=1,
    )
    video.subtitle_languages = set()

    class _DummySub(Subtitle):
        hash_verifiable = False

        def __init__(self, sub_id, provider_name, release_info, raw_bytes):
            super().__init__(Language("eng"), sub_id, original_format=True)
            self.provider_name = provider_name
            self.release_info = release_info
            self._raw = raw_bytes

        def get_matches(self, video):
            return {"series", "season", "episode"}

    ass_header = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n"
        "Style: Signs,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    signs_ass = (
        ass_header
        + "".join(
            f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i + 1:02d}.00,Signs,,0,0,0,,{{\\pos(100,100)}}S{i}\n"
            for i in range(1, 25)
        )
    ).encode("utf-8")
    good_ass = (
        ass_header
        + "".join(
            f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i + 1:02d}.00,Default,,0,0,0,,Line {i}\n"
            for i in range(1, 45)
        )
    ).encode("utf-8")

    # Provider 1 returns only a signs-only ASS candidate; Provider 2 returns a full-dialogue ASS.
    cand_p1 = _DummySub("p1-signs", "prov1", "Frieren.S01E01.ass", signs_ass)
    cand_p2 = _DummySub("p2-good", "prov2", "Frieren.S01E01.ass", good_ass)

    pool = SZProviderPool(providers=["prov1", "prov2"])

    def fake_list_prioritized(
        v,
        langs,
        min_score=0,
        provider_order=None,
        exhaustive=False,
        report_stop=False,
        cancel=None,
    ):
        order = provider_order or list(pool.providers)
        first = order[0]
        if first == "prov1":
            return ([cand_p1], "prov1") if report_stop else [cand_p1]
        return ([cand_p2], None) if report_stop else [cand_p2]

    def fake_download_sub(sub):
        sub.content = sub._raw
        return sub.is_valid()

    pool.list_subtitles_prioritized = fake_list_prioritized
    pool.download_subtitle = fake_download_sub

    sink: list[dict] = []
    prefs = {"ignore_signs_only_tracks": True, "avoid_dubtitles": True}
    guard = lambda s, *, downloaded=True: check_anime_candidate_guard(  # noqa: E731
        s, prefs, duration_seconds=1440, downloaded=downloaded, use_original_format=True
    )

    result = download_best_subtitles(
        videos={video},
        languages={Language("eng")},
        pool_instance=pool,
        min_score=0,
        use_original_format=True,
        use_provider_priority=True,
        candidate_sink=sink,
        candidate_guard=guard,
    )
    assert len(result[video]) == 1
    assert result[video][0].id == "p2-good"
    assert any(
        r["provider_name"] == "prov1"
        and r.get("rejected_reason") == "signs_only_content"
        for r in sink
    )


def test_manual_search_binds_profile_anime_prefs_in_host_search_context():
    from app.get_providers import get_anime_format_score_modifier
    from provider_hub.capabilities import current_search_context
    from subtitles import manual as manual_mod

    observed: dict[str, object] = {}

    def fake_inner(*args, **kwargs):
        ctx = current_search_context()
        observed["ctx"] = dict(ctx) if ctx else None
        ass_sub = SimpleNamespace(
            format="ass",
            filename="ep01.ass",
            language=SimpleNamespace(forced=False, hi=False),
        )
        observed["modifier"] = get_anime_format_score_modifier(ass_sub)
        return []

    fake_profile = {
        "profileId": 9,
        "plugin_options": {},
        "prefer_ass": True,
        "ignore_signs_only_tracks": True,
        "avoid_dubtitles": False,
    }
    with (
        patch("subtitles.pool._update_pool", return_value=False),
        patch.object(manual_mod, "get_profiles_list", return_value=fake_profile),
        patch.object(manual_mod, "_manual_search", side_effect=fake_inner),
    ):
        manual_mod.manual_search(
            "/anime/ep01.mkv", 9, ["jimaku"], None, "Show", "series", observed=False
        )

    assert observed["ctx"] is not None
    assert observed["ctx"]["profile_anime_prefs"]["prefer_ass"] is True
    assert observed["modifier"] == 10


def test_media_sources_embedded_listing_filters_signs_only_when_opted_in():
    from media_sources import indexer as ms_indexer

    fake_data = {"streams": []}
    tracks = [
        ("eng", False, False, "ass", "Signs & Songs"),
        ("eng", True, False, "ass", "Signs & Songs"),
        ("eng", False, False, "ass", "Full Dialogue"),
    ]
    with (
        patch.object(
            ms_indexer, "embedded_subtitles_from_metadata", return_value=tracks
        ),
        patch.object(
            ms_indexer,
            "alpha2_from_alpha3",
            side_effect=lambda lang: "en" if lang == "eng" else None,
        ),
    ):
        kept_default = ms_indexer._embedded_listing(fake_data, ignore_signs_only=False)
        kept_filtered = ms_indexer._embedded_listing(fake_data, ignore_signs_only=True)

    # Default keeps all three tracks.
    assert len(kept_default) == 3
    # Opt-in drops only the non-forced Signs & Songs track, keeping forced + full dialogue.
    assert len(kept_filtered) == 2
    assert [entry[0] for entry in kept_filtered] == ["en:forced", "en"]
    assert kept_filtered[1][4] == "Full Dialogue"


def test_settings_save_queues_embedded_reindex_only_when_ignore_signs_toggles():
    from api.system import settings as settings_api

    queued_recalc: list[bool] = []
    queued_reindex: list[list[int]] = []

    with (
        patch.object(settings_api, "event_stream"),
        patch.object(
            settings_api,
            "queue_missing_subtitles_recalculation",
            side_effect=lambda: queued_recalc.append(True) or "job-recalc",
        ),
        patch.object(
            settings_api,
            "queue_embedded_reindex_for_profiles",
            side_effect=lambda pids: queued_reindex.append(list(pids)) or "job-reindex",
        ),
        patch.object(settings_api.settings.general, "use_embedded_subs", True),
    ):
        # No signs-only change -> only recalculation queued.
        assert (
            settings_api._after_settings_rows(
                [], [{"profileId": 3}], signs_only_changed_profile_ids=[]
            )
            is True
        )
        assert len(queued_recalc) == 1
        assert queued_reindex == []

        # Signs-only toggled on profile 3 -> both recalculation and embedded reindex queued.
        assert (
            settings_api._after_settings_rows(
                [], [{"profileId": 3}], signs_only_changed_profile_ids=[3]
            )
            is True
        )
        assert len(queued_recalc) == 2
        assert queued_reindex == [[3]]
