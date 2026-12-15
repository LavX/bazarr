# coding=utf-8
"""The v2 translation runtime: engine instances, connections and everything built on them.

One switch, ``translator.runtime_v2``, decides whether any of it runs. It is on
by default, it is not offered by the settings API, and ``runtime_v2_enabled`` is
the only place that reads it for dispatch. Startup code (the translator plugin
kind's ``register_when_enabled``, the scrub refresh in init.py) reads the same
setting directly, so a switched-off boot never imports this package. Callers branch on that function at the dispatch
boundary (enqueue, the availability gate, route registration) and nowhere else.
Modules in this package may be imported with the switch off; they must not run.
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

SWITCH_PATH = "translator.runtime_v2"

_REQUIRED_TABLES = frozenset(
    {
        "translator_engine_instances",
        "translator_connections",
        "translator_secrets",
        "translator_jobs",
        "translator_checkpoints",
        "translation_history",
        "translation_history_connections",
        "translation_usage",
        "translation_budgets",
    }
)
# A positive answer is final for the process: tables are never dropped while it runs.
_tables_present = False
# A negative answer (the revisions are not applied yet, or the check failed) is remembered for a while, so a
# caller that asks on every pass does not inspect the database each time, and a failing check is not logged
# on every pass.
ABSENT_RECHECK_SECONDS = 30.0
_absent_until = 0.0


def runtime_v2_flag() -> bool:
    """The switch alone, read straight from the settings. Touches no database."""
    try:
        from app.config import settings

        return getattr(settings.translator, "runtime_v2", False) is True
    except Exception:
        return False


def _runtime_tables_exist() -> bool:
    global _tables_present, _absent_until
    if _tables_present:
        return True
    if time.monotonic() < _absent_until:
        return False
    try:
        from sqlalchemy import inspect

        from app.database import engine

        present = _REQUIRED_TABLES <= set(inspect(engine).get_table_names())
    except Exception:
        logger.exception("Could not check for the translation runtime tables")
        _absent_until = time.monotonic() + ABSENT_RECHECK_SECONDS
        return False
    _tables_present = present
    if not present:
        _absent_until = time.monotonic() + ABSENT_RECHECK_SECONDS
    return present


def runtime_v2_enabled() -> bool:
    """True when the switch is on and the runtime tables exist.

    With the switch off this returns False before it looks at the database.
    """
    if not runtime_v2_flag():
        return False
    return _runtime_tables_exist()


_startup_done = False
_startup_lock = threading.Lock()


def run_startup_tasks() -> bool:
    """What the runtime does once per process when the tables are there: register the stored secrets for the log scrubber
    and mark the jobs the last run was in the middle of to be retried. True once they have run.

    Called from init.py and again right after the migrations. On the first start after an upgrade the tables do not
    exist at init, so the first call does nothing (and logs nothing); the second one asks the database afresh, with no
    wait for the remembered "tables missing" answer to expire, and does the work as soon as the migration made them. With
    the switch off it does nothing at all.
    """
    global _startup_done, _absent_until
    if _startup_done or not runtime_v2_flag():
        return _startup_done
    with _startup_lock:
        if _startup_done:
            return True
        _absent_until = 0.0
        if not runtime_v2_enabled():
            return False
        from app.config import settings
        from secret_store.scrub import refresh_secret_values

        from .dispatch import recover_after_restart

        refresh_secret_values(settings)
        recover_after_restart()
        _startup_done = True
        return True
