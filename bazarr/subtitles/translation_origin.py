# coding=utf-8
"""Canonical classification of subtitle translation and generation origin.

Separates user-owned Bazarr+ translations/transcriptions from third-party
provider machine translations (MT) and third-party provider AI subtitles so
blocking, penalizing, upgrading, or purging third-party MT can never affect
Bazarr+'s own AI Translator or ``autotranslate``.
"""

from __future__ import annotations

from subtitles.mismatch import GENERATED_SUBTITLE_PROVIDERS

ORIGIN_USER_TRANSLATED = "user_translated"
ORIGIN_USER_GENERATED = "user_generated"
ORIGIN_THIRD_PARTY_MT = "third_party_mt"
ORIGIN_THIRD_PARTY_AI = "third_party_ai"
ORIGIN_PROVIDER_HUMAN = "provider_human"

# Actions that represent a provider download / manual download / upgrade.
PROVIDER_HISTORY_ACTIONS = frozenset({1, 2, 3})

# Actions that replace the on-disk subtitle file (including action=0 delete
# so a subsequent re-index breaks stale provenance).
FILE_REPLACING_HISTORY_ACTIONS = frozenset({0, 1, 2, 3, 4, 6, 8})


def _normalized_provider(provider: str | None) -> str:
    if not isinstance(provider, str):
        return ""
    return provider.strip().lower()


def _as_bool_flag(value) -> bool:
    return value is True or value == 1


def is_user_owned_provider(provider: str | None) -> bool:
    """Whether ``provider`` is a host-owned Bazarr+ generator/translator."""
    return _normalized_provider(provider) in GENERATED_SUBTITLE_PROVIDERS


def is_user_owned_translation(
    *, action: int | None = None, provider: str | None = None
) -> bool:
    """Host-authoritative check for user-owned Bazarr+ translation/generation.

    Never worker-settable: determined strictly by host history action (6) or
    host-owned provider identity (``whisperai``, ``autotranslate``).
    """
    return action == 6 or is_user_owned_provider(provider)


def is_user_owned_subtitle(subtitle) -> bool:
    """Whether a Subtitle candidate belongs to a host-owned provider."""
    return is_user_owned_provider(getattr(subtitle, "provider_name", None))


def is_third_party_machine_translated(subtitle) -> bool:
    """Whether a Subtitle candidate is a third-party provider machine translation."""
    if is_user_owned_subtitle(subtitle):
        return False
    return getattr(subtitle, "machine_translated", False) is True


def is_third_party_ai_translated(subtitle) -> bool:
    """Whether a Subtitle candidate is a third-party provider AI translation (not MT)."""
    if is_user_owned_subtitle(subtitle):
        return False
    if is_third_party_machine_translated(subtitle):
        return False
    return getattr(subtitle, "ai_translated", False) is True


def is_third_party_machine_translated_row(
    *,
    action: int | None = None,
    provider: str | None = None,
    machine_translated=None,
) -> bool:
    """Whether a history row represents a third-party provider MT subtitle."""
    if is_user_owned_translation(action=action, provider=provider):
        return False
    return _as_bool_flag(machine_translated)


def is_third_party_ai_translated_row(
    *,
    action: int | None = None,
    provider: str | None = None,
    ai_translated=None,
    machine_translated=None,
) -> bool:
    """Whether a history row represents a third-party provider AI subtitle (not MT)."""
    if is_user_owned_translation(action=action, provider=provider):
        return False
    if _as_bool_flag(machine_translated):
        return False
    return _as_bool_flag(ai_translated)


def classify_subtitle_origin(subtitle) -> str:
    """Return the canonical origin constant for a Subtitle candidate."""
    provider = _normalized_provider(getattr(subtitle, "provider_name", None))
    if provider == "whisperai":
        return ORIGIN_USER_GENERATED
    if provider == "autotranslate":
        return ORIGIN_USER_TRANSLATED
    if getattr(subtitle, "machine_translated", False) is True:
        return ORIGIN_THIRD_PARTY_MT
    if getattr(subtitle, "ai_translated", False) is True:
        return ORIGIN_THIRD_PARTY_AI
    return ORIGIN_PROVIDER_HUMAN


def classify_history_origin(
    *,
    action: int | None = None,
    provider: str | None = None,
    ai_translated=None,
    machine_translated=None,
) -> str:
    """Return the canonical origin constant for a history row."""
    normalized = _normalized_provider(provider)
    if normalized == "whisperai":
        return ORIGIN_USER_GENERATED
    if action == 6 or normalized == "autotranslate":
        return ORIGIN_USER_TRANSLATED
    if _as_bool_flag(machine_translated):
        return ORIGIN_THIRD_PARTY_MT
    if _as_bool_flag(ai_translated):
        return ORIGIN_THIRD_PARTY_AI
    return ORIGIN_PROVIDER_HUMAN


def history_origin_and_provider_conditions(
    *,
    provider_col,
    action_col,
    ai_col,
    mt_col,
    provider: str | None = None,
    origin: str | None = None,
    is_int_flags: bool = False,
) -> list:
    """Build SQLAlchemy WHERE clauses for History provider and origin filters."""
    import sqlalchemy as sa

    conditions = []
    if provider and isinstance(provider, str) and provider.strip():
        conditions.append(
            sa.func.lower(sa.func.coalesce(provider_col, ""))
            == provider.strip().lower()
        )

    if origin and isinstance(origin, str) and origin.strip():
        normalized = origin.strip().lower()
        if normalized == "provider_ai":
            normalized = ORIGIN_THIRD_PARTY_AI

        user_providers = tuple(sorted(GENERATED_SUBTITLE_PROVIDERS))
        user_owned = sa.or_(
            action_col == 6,
            sa.func.lower(sa.func.coalesce(provider_col, "")).in_(user_providers),
        )
        if is_int_flags:
            mt_true = mt_col == 1
            mt_not_true = sa.func.coalesce(mt_col, 0) != 1
            ai_true = ai_col == 1
            ai_not_true = sa.func.coalesce(ai_col, 0) != 1
        else:
            mt_true = mt_col.is_(True)
            mt_not_true = mt_col.is_not(True)
            ai_true = ai_col.is_(True)
            ai_not_true = ai_col.is_not(True)

        if normalized == ORIGIN_USER_TRANSLATED:
            conditions.append(user_owned)
        elif normalized == ORIGIN_THIRD_PARTY_MT:
            conditions.append(sa.and_(sa.not_(user_owned), mt_true))
        elif normalized == ORIGIN_THIRD_PARTY_AI:
            conditions.append(sa.and_(sa.not_(user_owned), mt_not_true, ai_true))
        elif normalized == ORIGIN_PROVIDER_HUMAN:
            conditions.append(sa.and_(sa.not_(user_owned), mt_not_true, ai_not_true))

    return conditions
