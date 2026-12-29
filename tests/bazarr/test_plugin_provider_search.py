# coding=utf-8
"""A plugin's own provider search uses the providers that are switched on now."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from provider_hub import host_ops
from subtitles import pool


@pytest.fixture
def providers(monkeypatch):
    """The providers the user has switched on, and the ones each search was given."""
    state = SimpleNamespace(on=["one"], asked=[])
    monkeypatch.setattr(pool, "_pools", {})
    monkeypatch.setattr(pool, "get_providers_sorted", lambda: list(state.on))
    monkeypatch.setattr(
        pool, "get_providers_auth", lambda: {name: {} for name in state.on}
    )
    monkeypatch.setattr(pool, "_blacklist", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        pool,
        "get_ban_list",
        lambda profile_id: {"must_contain": [], "must_not_contain": []},
    )
    monkeypatch.setattr(pool, "get_language_equals", list)

    class Searched(Exception):
        """Far enough: the providers are chosen before the video is read."""

    def get_video(*args, **kwargs):
        state.asked.append(kwargs["providers"])
        raise Searched

    monkeypatch.setattr("subtitles.utils.get_video", get_video)
    state.Searched = Searched
    return state


def test_a_search_follows_the_providers_that_are_on_now(
    tmp_path, monkeypatch, providers
):
    video = tmp_path / "film.mkv"
    video.write_bytes(b"video")
    monkeypatch.setattr(
        host_ops,
        "resolve_media_target",
        lambda raw: SimpleNamespace(
            media_type="movie",
            item_id=1,
            arr_instance_id=None,
            video_path=str(video),
            profile_id=2,
            title="Film",
            scene_name=None,
        ),
    )

    def search():
        with pytest.raises(providers.Searched):
            host_ops.host_subtitles_call(
                {
                    "op": "search",
                    "target": {"media_type": "movie", "id": 1},
                    "target_language": "hun",
                },
                timeout=30.0,
            )

    search()
    providers.on = ["two", "three"]
    search()
    assert [sorted(names) for names in providers.asked] == [["one"], ["three", "two"]]
