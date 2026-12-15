# coding=utf-8
"""Standalone Media Sources Series detail summary and group history API tests."""

from types import SimpleNamespace

from media_source_helpers import add_group, add_item, add_source, video
from test_media_sources_no_change import HEADERS
import test_media_sources_no_change as legacy

arr_library = legacy.arr_library
client = legacy.client
everything_uses_the_test_database = legacy.everything_uses_the_test_database


def test_source_show_group_exposes_file_counts_audio_and_group_history(
    client, arr_library, tmp_path
):
    from media_sources import history, indexer, repository
    from media_sources.context import resolve_item

    source, library, root = add_source(
        arr_library,
        tmp_path,
        content_kind="series",
        name="Local TV",
        folder="local_tv",
        profile_id=1,
    )
    group_id = add_group(
        arr_library,
        source,
        library,
        kind="show",
        title="The Goldbergs",
        tvdb_id=269653,
    )
    ep1_path = video(root / "The.Goldbergs.S05E05.mkv")
    ep2_path = video(root / "The.Goldbergs.S05E06.mkv")
    ep3_path = video(root / "The.Goldbergs.S05E07.mkv")
    ep1_id = add_item(
        arr_library,
        source,
        library,
        ep1_path,
        kind="episode",
        group_id=group_id,
        title="Jackie Likes Star Trek",
        season=5,
        episode=5,
    )
    ep2_id = add_item(
        arr_library,
        source,
        library,
        ep2_path,
        kind="episode",
        group_id=group_id,
        title="Girl Talk",
        season=5,
        episode=6,
    )
    ep3_id = add_item(
        arr_library,
        source,
        library,
        ep3_path,
        kind="episode",
        group_id=group_id,
        title="Shadowed Episode",
        season=5,
        episode=7,
    )
    indexer.index_item(ep1_id)
    indexer.index_item(ep2_id)
    indexer.index_item(ep3_id)
    arr_library.execute(
        repository.Items.update()
        .where(repository.Items.c.id == ep1_id)
        .values(
            audio_language='["English", "Hungarian"]',
            missing_subtitles='["hu"]',
        )
    )
    arr_library.execute(
        repository.Items.update()
        .where(repository.Items.c.id == ep2_id)
        .values(
            audio_language='["English"]',
            missing_subtitles='["en", "hu"]',
        )
    )
    arr_library.execute(
        repository.Items.update()
        .where(repository.Items.c.id == ep3_id)
        .values(
            audio_language='["English"]',
            missing_subtitles='["de", "fr"]',
            arr_shadow=1,
        )
    )
    arr_library.commit()

    # Verify group summary counts (shadowed missing subtitles excluded) and aggregated audio
    r = client.get(f"/api/sources/groups/{group_id}?kind=show", headers=HEADERS)
    assert r.status_code == 200
    assert r.json["episode_file_count"] == 3
    assert r.json["episode_missing_count"] == 3
    assert r.json["audio_language"] == ["English", "Hungarian"]

    # Log a history entry for ep1 and verify GET /api/sources/groups/<id>/history
    ep1_ctx = resolve_item(ep1_id)
    result = SimpleNamespace(
        path=ep1_ctx.path,
        subs_path=str(ep1_path.with_suffix(".en.srt")),
        language_code="en",
        language="English",
        provider="opensubtitlescom",
        score=340,
        subs_id="sub-123",
        message="Downloaded English subtitle",
        matched={"series", "season", "episode"},
        not_matched={"release_group"},
    )
    history.history_log_source(1, ep1_ctx, result)

    hr = client.get(f"/api/sources/groups/{group_id}/history", headers=HEADERS)
    assert hr.status_code == 200
    assert hr.json["total"] == 1
    row = hr.json["data"][0]
    assert row["item_id"] == ep1_id
    assert row["provider"] == "opensubtitlescom"
    assert row["score"] is not None
    assert "series" in row["matches"]

    # Non-existent group returns 404
    missing = client.get("/api/sources/groups/999999/history", headers=HEADERS)
    assert missing.status_code == 404


def test_source_league_group_exposes_file_counts_audio_and_group_history(
    client, arr_library, tmp_path
):
    from media_sources import history, indexer, repository
    from media_sources.context import resolve_item

    source, library, root = add_source(
        arr_library,
        tmp_path,
        content_kind="sports",
        name="Local Sports",
        folder="local_sports",
        profile_id=1,
    )
    league_id = add_group(
        arr_library,
        source,
        library,
        kind="league",
        title="NHL",
    )
    ev1_path = video(root / "NHL.2026.Sharks.vs.Wild.mkv")
    ev2_path = video(root / "NHL.2026.Oilers.vs.Flames.mkv")
    ev1_id = add_item(
        arr_library,
        source,
        library,
        ev1_path,
        kind="sports_event",
        group_id=league_id,
        title="San Jose Sharks vs Minnesota Wild",
        season=2026,
        episode=449,
    )
    ev2_id = add_item(
        arr_library,
        source,
        library,
        ev2_path,
        kind="sports_event",
        group_id=league_id,
        title="Edmonton Oilers vs Calgary Flames",
        season=2026,
        episode=450,
    )
    indexer.index_item(ev1_id)
    indexer.index_item(ev2_id)
    arr_library.execute(
        repository.Items.update()
        .where(repository.Items.c.id == ev1_id)
        .values(
            audio_language='["English"]',
            missing_subtitles='["hu"]',
        )
    )
    arr_library.execute(
        repository.Items.update()
        .where(repository.Items.c.id == ev2_id)
        .values(
            audio_language='["English", "French"]',
            missing_subtitles='["en", "hu"]',
        )
    )
    arr_library.commit()

    r = client.get(f"/api/sources/groups/{league_id}?kind=league", headers=HEADERS)
    assert r.status_code == 200
    assert r.json["event_file_count"] == 2
    assert r.json["event_missing_count"] == 3
    assert r.json["audio_language"] == ["English", "French"]

    ev1_ctx = resolve_item(ev1_id)
    result = SimpleNamespace(
        path=ev1_ctx.path,
        subs_path=str(ev1_path.with_suffix(".en.srt")),
        language_code="en",
        language="English",
        provider="whisperai",
        score=100,
        subs_id="sub-sport-1",
        message="Transcribed English subtitle",
        matched={"title"},
        not_matched=set(),
    )
    history.history_log_source(1, ev1_ctx, result)

    hr = client.get(
        f"/api/sources/groups/{league_id}/history?kind=league", headers=HEADERS
    )
    assert hr.status_code == 200
    assert hr.json["total"] == 1
    row = hr.json["data"][0]
    assert row["item_id"] == ev1_id
    assert row["provider"] == "whisperai"

    # Mismatched kind filter returns 404
    wrong = client.get(
        f"/api/sources/groups/{league_id}/history?kind=show", headers=HEADERS
    )
    assert wrong.status_code == 404
