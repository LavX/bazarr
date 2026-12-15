# coding=utf-8
"""Release-group matching on scene-style vs raw release tags.

``update_matches`` searches whatever release text it is handed for the video's
release group. Injecting the series title into the text that feeds
``update_matches`` lets a group name occurring inside the show's own title score
an unearned ``release_group`` match. Catalog providers like gestdown keep
their raw ``releases`` separate from display-only ``release_info`` for this
reason, while ``HubWorkerSubtitle.get_matches`` runs ``update_matches`` against
``release_info``.
"""

import sys

sys.path.insert(0, "custom_libs")


def _episode(release_group):
    from subliminal_patch.core import Episode

    episode = Episode(
        "LOL.Last.One.Laughing.S01E02.1080p.WEB-DL.mkv",
        "LOL Last One Laughing",
        1,
        2,
        release_group=release_group,
    )
    episode.source = "Web"
    episode.resolution = "1080p"
    return episode


def _hub_subtitle(release_info):
    from provider_hub.protocol import HubWorkerSubtitle
    from subzero.language import Language

    sub = HubWorkerSubtitle(
        provider_name="gestdown",
        source_provider="gestdown",
        worker_id="1",
        language=Language("eng"),
        provider_payload={},
    )
    sub.matches = {"title", "series", "season", "episode", "tvdb_id"}
    sub.release_info = release_info
    return sub


def test_raw_release_without_series_title_scores_no_release_group_match():
    from subliminal_patch.providers.utils import update_matches

    matches = {"title", "series", "season", "episode", "tvdb_id"}
    update_matches(matches, _episode("LOL"), ["WEB-DL"])

    assert "release_group" not in matches


def test_a_group_the_subtitle_really_names_still_matches():
    from subliminal_patch.providers.utils import update_matches

    matches = {"title", "series", "season", "episode", "tvdb_id"}
    update_matches(matches, _episode("DEFLATE"), ["Bluray.x264-DEFLATE"])

    assert "release_group" in matches


def test_hub_subtitle_get_matches_scores_matching_release_group():
    sub = _hub_subtitle("Show.S01E02.1080p.WEB-DL.x264-DEFLATE")

    matches = sub.get_matches(_episode("DEFLATE"))

    assert "release_group" in matches
    assert "source" in matches


def test_hub_subtitle_get_matches_does_not_match_unrelated_release_group():
    sub = _hub_subtitle("Show.S01E02.1080p.WEB-DL-NTb")

    matches = sub.get_matches(_episode("DEFLATE"))

    assert "release_group" not in matches


def test_hub_subtitle_get_matches_stays_idempotent_across_repeated_calls():
    sub = _hub_subtitle("Show.S01E02.Bluray.x264-DEFLATE")
    video = _episode("DEFLATE")

    first = sub.get_matches(video)
    second = sub.get_matches(video)

    assert first == second
    assert "release_group" in first
