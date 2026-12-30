# coding=utf-8

"""Whether the configured translator can do anything at all.

A language profile can ask for a language to be translated from another. Every
queue path that can hand a language to the translator asks this first so a
switched-off or half-configured translator never queues a job that dies while
keeping the language away from provider searches. The answer never raises,
because a configuration that cannot be read is just another unavailable
translator with the reason why.
"""

import logging

from typing import NamedTuple


class TranslationAvailability(NamedTuple):
    """One answer to whether a translation can run, and why when it cannot."""

    available: bool
    reason: str


RUNTIME_UNAVAILABLE = "The translation runtime is not available"
NON_AI_PLUGIN_IDS = frozenset({"google_translate", "lingarr"})


def runtime_active():
    """Whether the v2 runtime tables exist and can answer translation gates."""
    try:
        from .runtime import runtime_v2_enabled

        return runtime_v2_enabled()
    except Exception:
        return False


def translation_available(translator_type=None, pin=None):
    """The configured translator's answer to "can you translate", with a reason.

    ``translator_type`` is accepted for caller compatibility and ignored now that
    all translations run through the v2 runtime.

    ``pin`` is a manual pick (see ``pick.pin_value``): one back end, or one
    engine that has none. It is answered for that pick, whatever engine is
    selected.
    """
    del translator_type
    if not runtime_active():
        return TranslationAvailability(False, RUNTIME_UNAVAILABLE)
    if pin is not None:
        from .runtime.gate import pinned_gate

        picked = pinned_gate(pin)
        return TranslationAvailability(picked.available, picked.reason)
    from .runtime.gate import translation_gate

    return translation_gate()


def ai_translator_configured():
    """Whether an AI translator engine is selected and the gate lets it run.

    Onboarding offers AI translation to installs that have not set it up. That
    is a narrower question than whether anything can translate, because the
    shipped Google engine always can (and Lingarr is a bridge to an external
    service).
    """
    if not runtime_active():
        return False
    try:
        from app.database import database

        from .runtime.gate import engine_state
        from .runtime.store import TranslatorStore

        store = TranslatorStore(database)
        engine_id, _fallback = store.pointers()
        if engine_id is None:
            return False
        instance = store.get_instance(engine_id, fresh=True)
        if instance is None or instance.plugin_id in NON_AI_PLUGIN_IDS:
            return False
        return engine_state(store, instance).available
    except Exception as e:
        logging.error("BAZARR cannot read the translator configuration: %s", e)
        return False
