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
