# coding=utf-8

"""Availability gate tests for the v2 translation runtime."""

from types import SimpleNamespace

import pytest

from subtitles.tools.translate import availability
from subtitles.tools.translate.runtime import gate


def test_translation_available_delegates_to_runtime_gate(monkeypatch):
    monkeypatch.setattr(availability, "runtime_active", lambda: True)
    monkeypatch.setattr(
        gate,
        "translation_gate",
        lambda: availability.TranslationAvailability(True, ""),
    )

    assert availability.translation_available() == (True, "")
    assert availability.translation_available("openrouter") == (True, "")


def test_translation_available_reports_unavailable_when_tables_missing(monkeypatch):
    monkeypatch.setattr(availability, "runtime_active", lambda: False)

    assert availability.translation_available() == (
        False,
        availability.RUNTIME_UNAVAILABLE,
    )
    assert availability.translation_available(pin=42) == (
        False,
        availability.RUNTIME_UNAVAILABLE,
    )


def test_translation_available_forwards_manual_pin_to_pinned_gate(monkeypatch):
    monkeypatch.setattr(availability, "runtime_active", lambda: True)
    seen = []

    def fake_pinned(pin):
        seen.append(pin)
        return gate.GateResult(False, "Pinned engine is off", "not_configured", 7)

    monkeypatch.setattr(gate, "pinned_gate", fake_pinned)

    assert availability.translation_available(pin=9) == (
        False,
        "Pinned engine is off",
    )
    assert seen == [9]


@pytest.mark.parametrize(
    "plugin_id, engine_ok, expected",
    [
        ("google_translate", True, False),
        ("lingarr", True, False),
        ("ai_translator", False, False),
        ("ai_translator", True, True),
        ("custom_ai", True, True),
    ],
)
def test_ai_translator_configured_distinguishes_ai_engines_from_google_and_lingarr(
    monkeypatch, plugin_id, engine_ok, expected
):
    from subtitles.tools.translate.runtime import store as store_module

    class FakeStore:
        def __init__(self, _db):
            pass

        def pointers(self):
            return (1, None)

        def get_instance(self, instance_id, fresh=False):
            return SimpleNamespace(id=instance_id, plugin_id=plugin_id)

    monkeypatch.setattr(availability, "runtime_active", lambda: True)
    monkeypatch.setattr(store_module, "TranslatorStore", FakeStore)
    monkeypatch.setattr(
        gate,
        "engine_state",
        lambda _store, _inst: gate.GateResult(engine_ok, "", "", 1),
    )

    assert availability.ai_translator_configured() is expected


def test_ai_translator_configured_returns_false_when_none_selected_or_unreadable(
    monkeypatch,
):
    from subtitles.tools.translate.runtime import store as store_module

    monkeypatch.setattr(availability, "runtime_active", lambda: False)
    assert availability.ai_translator_configured() is False

    class EmptyStore:
        def __init__(self, _db):
            pass

        def pointers(self):
            return (None, None)

    monkeypatch.setattr(availability, "runtime_active", lambda: True)
    monkeypatch.setattr(store_module, "TranslatorStore", EmptyStore)
    assert availability.ai_translator_configured() is False

    class BrokenStore:
        def __init__(self, _db):
            raise RuntimeError("database unavailable")

    monkeypatch.setattr(store_module, "TranslatorStore", BrokenStore)
    assert availability.ai_translator_configured() is False
