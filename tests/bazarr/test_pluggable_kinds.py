# coding=utf-8
"""Unit tests for sync_engine, ocr_engine, notifier, and media_source plugin kinds."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BAZARR_DIR = Path(__file__).resolve().parents[2] / "bazarr"
if str(BAZARR_DIR) not in sys.path:
    sys.path.insert(0, str(BAZARR_DIR))

from provider_hub import kinds as plugin_kinds  # noqa: E402
from provider_hub.hooks import dispatch as kind_dispatch  # noqa: E402
from provider_hub.kinds.live import LiveWorkerKind  # noqa: E402


@pytest.mark.parametrize(
    ("kind_name", "kind_api", "primary_op"),
    [
        (plugin_kinds.SYNC_ENGINE, "bazarr.sync_engine.v1", "sync"),
        (plugin_kinds.OCR_ENGINE, "bazarr.ocr_engine.v1", "recognize"),
        (plugin_kinds.NOTIFIER, "bazarr.notifier.v1", "send"),
        (plugin_kinds.MEDIA_SOURCE, "bazarr.media_source.v1", "list_items"),
    ],
)
def test_new_pluggable_kinds_are_registered(
    kind_name: str, kind_api: str, primary_op: str
) -> None:
    kind = plugin_kinds.get_kind(kind_name)
    assert isinstance(kind, LiveWorkerKind)
    assert kind.name == kind_name
    assert kind.kind_api == kind_api
    assert kind_api in kind.kind_apis
    assert plugin_kinds.kind_for_api(kind_api) is kind
    assert "describe" in kind.public_ops
    assert primary_op in kind.public_ops
    assert kind_name in plugin_kinds.known_kinds()


def test_dispatch_notifier_plugins_isolates_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {
        "ntfy_one": {
            "provider_id": "ntfy_one",
            "kind": "notifier",
            "enabled": True,
            "state": "active",
            "active_version": "1.0.0",
            "manifest": {"permissions": ["network"]},
        },
        "broken_two": {
            "provider_id": "broken_two",
            "kind": "notifier",
            "enabled": True,
            "state": "active",
            "active_version": "1.0.0",
            "manifest": {"permissions": ["network"]},
        },
        "disabled_three": {
            "provider_id": "disabled_three",
            "kind": "notifier",
            "enabled": False,
            "state": "active",
            "active_version": "1.0.0",
            "manifest": {"permissions": ["network"]},
        },
    }
    monkeypatch.setattr(
        kind_dispatch.state,
        "active_installations",
        lambda kind=None: list(rows.values()),
    )
    monkeypatch.setattr(
        kind_dispatch.plugin_host,
        "installation",
        lambda plugin_id: rows.get(plugin_id),
    )
    monkeypatch.setattr(
        kind_dispatch.plugin_host,
        "optional_context_config",
        lambda plugin_id: (
            None,
            {"endpoint": f"https://{plugin_id}.invalid"},
            {"token": "secret-tok"},
        ),
    )

    calls: list[tuple[str, str, dict]] = []

    def fake_call(plugin_id: str, op: str, params: dict, **kwargs):
        calls.append((plugin_id, op, params))
        if plugin_id == "broken_two":
            raise RuntimeError("network down")
        return {"ok": True, "id": plugin_id}

    monkeypatch.setattr(kind_dispatch.plugin_host, "call_plugin", fake_call)

    outcomes = kind_dispatch.dispatch_notifier_plugins(
        title="Bazarr - Subtitle Downloaded",
        message="English downloaded",
        media={"title": "Sample Film"},
        links=[("IMDb", "https://www.imdb.com/title/tt0000001")],
    )
    assert len(outcomes) == 2
    by_id = {item["plugin_id"]: item for item in outcomes}
    assert by_id["ntfy_one"]["ok"] is True
    assert by_id["broken_two"]["ok"] is False
    assert "network down" in by_id["broken_two"]["error"]
    assert {c[0] for c in calls} == {"ntfy_one", "broken_two"}


def test_sync_ocr_and_media_source_dispatch_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {
        "offset_sync": {
            "provider_id": "offset_sync",
            "kind": "sync_engine",
            "enabled": True,
            "state": "active",
            "active_version": "1.0.0",
            "manifest": {"permissions": []},
        },
        "vlm_ocr": {
            "provider_id": "vlm_ocr",
            "kind": "ocr_engine",
            "enabled": True,
            "state": "active",
            "active_version": "1.0.0",
            "manifest": {"permissions": ["network"]},
        },
        "nfo_folder_source": {
            "provider_id": "nfo_folder_source",
            "kind": "media_source",
            "enabled": True,
            "state": "active",
            "active_version": "1.0.0",
            "manifest": {"permissions": ["media_read"]},
        },
    }
    monkeypatch.setattr(
        kind_dispatch.plugin_host,
        "installation",
        lambda plugin_id: rows.get(plugin_id),
    )
    monkeypatch.setattr(
        kind_dispatch.plugin_host,
        "optional_context_config",
        lambda plugin_id: (None, {"mode": "default"}, {"api_key": "k-123"}),
    )

    recorded: list[tuple[str, str, dict, dict]] = []

    def fake_call(plugin_id: str, op: str, params: dict, **kwargs):
        recorded.append((plugin_id, op, params, kwargs))
        return {"ok": True, "op": op}

    monkeypatch.setattr(kind_dispatch.plugin_host, "call_plugin", fake_call)

    assert (
        kind_dispatch.run_sync_engine("offset_sync", {"offset_ms": 200})["op"] == "sync"
    )
    assert (
        kind_dispatch.run_ocr_engine("vlm_ocr", {"language": "en"})["op"] == "recognize"
    )
    assert (
        kind_dispatch.run_media_source("nfo_folder_source", {"limit": 10})["op"]
        == "list_items"
    )

    assert [(r[0], r[1]) for r in recorded] == [
        ("offset_sync", "sync"),
        ("vlm_ocr", "recognize"),
        ("nfo_folder_source", "list_items"),
    ]
    assert recorded[0][3]["secrets"] == {"api_key": "k-123"}
    assert recorded[0][3]["network"] is False
    assert recorded[1][3]["network"] is True
    assert recorded[0][2]["request"]["config"] == {"mode": "default"}


def test_app_notifier_fires_plugins_even_without_apprise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ.setdefault("BAZARR_DATA_DIR", "/tmp")
    from app import notifier as app_notifier

    dispatched: list[dict] = []
    monkeypatch.setattr(app_notifier, "get_notifier_providers", lambda: [])
    monkeypatch.setattr(
        kind_dispatch,
        "has_active_plugins_of_kind",
        lambda kind: kind == plugin_kinds.NOTIFIER,
    )
    monkeypatch.setattr(
        kind_dispatch,
        "dispatch_notifier_plugins",
        lambda **kwargs: dispatched.append(kwargs) or [],
    )
    fake_source = SimpleNamespace(
        kind="movie",
        title="Sample Movie",
        year=2025,
        tmdb_id=123,
        imdb_id="tt0000123",
    )
    monkeypatch.setattr(
        "media_sources.context.source_item_title",
        lambda src: src.title,
    )
    app_notifier.send_notifications_source(
        fake_source,
        "English subtitles downloaded from subdl with a score of 95%.",
    )
    assert len(dispatched) == 1
    assert "Sample Movie" in dispatched[0]["message"]
