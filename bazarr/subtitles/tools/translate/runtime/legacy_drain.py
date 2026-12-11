# coding=utf-8
"""Watch the 2.7 sidecar and hold only the AI engine while its state is uncertain."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from threading import RLock
from uuid import uuid4

from sqlalchemy import text

from app.startup import LEGACY_TRANSLATOR_DRAIN_JOB_ID as JOB_ID

from .gate import HOLDS
from .legacy_sidecar import Activity, LegacySidecar
from .store import OFFICIAL_ENGINE_PLUGIN_ID
from .transaction import write_transaction

logger = logging.getLogger(__name__)

DRAIN_SECONDS = 10 * 60
WATCH_SECONDS = 5 * 60
POLL_SECONDS = 5
NOTICE_ACTION = "confirm_legacy_translator_stopped"
# A separate record keeps the original cutoff even if a settings migration is
# deferred or its owned engine is subsequently deleted.
_RECEIPT_ID = 2
_RECEIPT_LOCK = 0x7472616E7364726E


def _require_notice(state):
    state.pop("confirmed", None)
    state.setdefault("notice", uuid4().hex)


def _clear_notice(state):
    state.pop("confirmed", None)
    state.pop("notice", None)
    state.pop("saw_busy", None)


_DEFAULT_SIDECAR_URL = "http://subtitle-translator:8765"


def has_legacy_sidecar_config(section) -> bool:
    """Whether legacy OpenRouter/sidecar settings indicate a real sidecar could exist."""
    if getattr(section, "translator_type", None) == "openrouter":
        return True
    if str(getattr(section, "openrouter_api_key", "") or "").strip():
        return True
    if str(getattr(section, "openrouter_encryption_key", "") or "").strip():
        return True
    url = str(getattr(section, "openrouter_url", "") or "").strip().rstrip("/")
    return bool(url and url != _DEFAULT_SIDECAR_URL)


def has_pending_drain_receipt(session) -> bool:
    """Return True when the database already holds an unresolved legacy drain notice."""
    from app.database import TableTranslatorLegacyMigration

    row = session.get(
        TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
    )
    if row is None or not row.receipt:
        return False
    try:
        state = json.loads(row.receipt)
    except Exception:
        return False
    return bool(state.get("notice") or state.get("saw_busy"))


class LegacyDrain:
    def __init__(
        self,
        session,
        section,
        *,
        holds=HOLDS,
        clock=lambda: datetime.now(UTC),
        monotonic=time.monotonic,
        enabled=lambda: True,
    ):
        self._session = session
        self._section = section
        self._holds = holds
        self._clock = clock
        self._monotonic = monotonic
        self._enabled = enabled
        self._sidecar = LegacySidecar(section)
        self._lock = RLock()
        self._boot = None
        self._deadline = None

    def _receipt(self, change):
        from app.database import TableTranslatorLegacyMigration

        with write_transaction(self._session):
            if self._session.get_bind().dialect.name == "postgresql":
                self._session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"), {"key": _RECEIPT_LOCK}
                )
            row = self._session.get(
                TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
            )
            state = (
                json.loads(row.receipt)
                if row is not None
                else {"cutoff": self._boot.isoformat()}
            )
            change(state)
            encoded = json.dumps(state, sort_keys=True)
            if row is None:
                self._session.add(
                    TableTranslatorLegacyMigration(id=_RECEIPT_ID, receipt=encoded)
                )
            elif row.receipt != encoded:
                row.receipt = encoded
        return state

    def begin(self):
        with self._lock:
            if not self._enabled():
                return
            self._holds.pause_plugin_for_drain(OFFICIAL_ENGINE_PLUGIN_ID)
            self._boot = self._clock()
            self._receipt(lambda _state: None)

    def check(self) -> float | None:
        """One scheduled pass. Return a delay for fast polling within the drain window."""
        with self._lock:
            if not self._enabled():
                return None
            self._holds.pause_plugin_for_drain(OFFICIAL_ENGINE_PLUGIN_ID)
            state = self._receipt(lambda _state: None)
            now = self._monotonic()
            # A fast pass that was delayed past the bound becomes a normal watch pass.
            fast = self._deadline is not None and now < self._deadline
            deadline = (
                min(now + POLL_SECONDS, self._deadline) if fast else now + POLL_SECONDS
            )
            activity = self._sidecar.activity(deadline - now)
            if not self._enabled():
                return None
            if activity is Activity.BUSY:
                # Remember a busy answer before cancellation, outage or restart.
                state = self._receipt(
                    lambda item: (
                        _require_notice(item),
                        item.__setitem__("saw_busy", True),
                    )
                )
                if self._deadline is None:
                    self._deadline = now + DRAIN_SECONDS
                self._sidecar.cancel_queued_before(
                    datetime.fromisoformat(state["cutoff"]),
                    deadline - self._monotonic(),
                )
                next_delay = min(
                    POLL_SECONDS, self._deadline - self._monotonic() - POLL_SECONDS
                )
                return next_delay if next_delay > 0 else None

            if activity is Activity.IDLE:
                self._receipt(_clear_notice)
            elif activity is Activity.UNVERIFIED:
                self._receipt(_require_notice)
                return None
            elif (
                state.get("notice")
                and (
                    state.get("saw_busy")
                    or self._section.translator_type == "openrouter"
                )
            ) or (
                self._section.translator_type == "openrouter"
                and not state.get("confirmed")
            ):
                self._receipt(_require_notice)
                return None
            elif state.get("notice"):
                self._receipt(_clear_notice)

            self._deadline = None
            if self._enabled():
                self._holds.resume_plugin_after_drain(OFFICIAL_ENGINE_PLUGIN_ID)
            return None

    def confirm(self, notice: str) -> bool:
        """Record an explicit stopped-for-good answer for the current pause."""
        with self._lock:
            if not notice or not self._enabled() or self._boot is None:
                return False
            if self._receipt(lambda _state: None).get("notice") != notice:
                return False

            self._holds.pause_plugin_for_drain(OFFICIAL_ENGINE_PLUGIN_ID)
            activity = self._sidecar.activity(POLL_SECONDS)
            # An idle queue can release the hold during a watch pass. A sidecar
            # that still answers cannot be confirmed as stopped for good.
            if not self._enabled() or activity is not Activity.UNREACHABLE:
                return False
            confirmed = False

            def stop(state):
                nonlocal confirmed
                if state.get("notice") == notice:
                    _clear_notice(state)
                    state["confirmed"] = True
                    confirmed = True

            self._receipt(stop)
            if confirmed and self._enabled():
                self._deadline = None
                self._holds.resume_plugin_after_drain(OFFICIAL_ENGINE_PLUGIN_ID)
            return confirmed

    def notice(self) -> str | None:
        # Reads must not wait behind the network or start a write transaction.
        from app.database import TableTranslatorLegacyMigration

        if self._boot is None or not self._enabled():
            return None
        row = self._session.get(
            TableTranslatorLegacyMigration, _RECEIPT_ID, populate_existing=True
        )
        return json.loads(row.receipt).get("notice") if row is not None else None


_controller: LegacyDrain | None = None


def start_watching(scheduler):
    """Start after schema upgrade, with the hold already in place before jobs can run."""
    from app.config import settings
    from app.database import database
    from app.event_handler import event_stream

    from . import runtime_v2_flag

    global _controller
    drain = _controller = LegacyDrain(
        database, settings.translator, enabled=runtime_v2_flag
    )
    try:
        drain.begin()
    except Exception:
        logger.error("Unable to record the legacy translator drain at startup")

    def recheck():
        try:
            before = drain.notice()
            delay = drain.check()
            if delay is not None:
                scheduler.modify_job(
                    JOB_ID, next_run_time=datetime.now(UTC) + timedelta(seconds=delay)
                )
            if before != drain.notice():
                event_stream(type="badges")
        except Exception:
            logger.error("Unable to check the legacy translator drain")

    scheduler.add_job(
        recheck,
        "interval",
        seconds=WATCH_SECONDS,
        next_run_time=datetime.now(UTC),
        id=JOB_ID,
        name="Check legacy translator",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=WATCH_SECONDS,
    )


def announcement():
    try:
        notice = _controller.notice() if _controller is not None else None
    except Exception:
        return None
    if not notice:
        return None
    return {
        "text": "AI translation is paused\n\nWait for the old translator to finish, or stop and remove the "
        "sidecar container and its published port 8765 from Compose. Confirm only after it is stopped "
        "for good. Bazarr keeps checking for queued or running work. It can cancel only API jobs "
        "that are still queued and were created before the first upgrade.",
        "dismissible": False,
        "enabled": True,
        "timestamp": None,
        "action": NOTICE_ACTION,
        "action_token": notice,
    }


def confirm_stopped(notice: str) -> bool:
    try:
        return _controller is not None and _controller.confirm(notice)
    except Exception:
        logger.error(
            "Unable to save the confirmation that the legacy translator has stopped"
        )
        return False
