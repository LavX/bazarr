# -*- coding: utf-8 -*-
import os
import sys
from tempfile import TemporaryDirectory

# Set the default before any child conftest imports application configuration.
# Explicit lane configuration remains authoritative. Keep this directory alive
# until process shutdown so late worker cleanup cannot touch a reused path.
# Under pytest-xdist each worker receives its own isolated temp directory unless
# an external caller explicitly supplied BAZARR_CONFIG_DIR.
_test_config = None
_xdist_worker = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
_inherited_default = os.environ.get("BAZARR_TEST_CONFIG_DEFAULT", "").strip()
if not os.environ.get("BAZARR_CONFIG_DIR", "").strip() or (
    _xdist_worker
    and _inherited_default
    and os.environ.get("BAZARR_CONFIG_DIR") == _inherited_default
):
    _prefix = f"bazarr-test-{_xdist_worker}-" if _xdist_worker else "bazarr-test-"
    _test_config = TemporaryDirectory(prefix=_prefix)
    os.environ["BAZARR_CONFIG_DIR"] = _test_config.name
    if not _xdist_worker:
        os.environ["BAZARR_TEST_CONFIG_DEFAULT"] = _test_config.name

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../bazarr/"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../custom_libs/"))

# Prepare the data tree for every suite, including compat, before application
# imports can open the database. Tests do not run the full application boot
# that normally creates these directories. Match get_args path normalization.
_TEST_CONFIG_DIR = os.path.realpath(os.environ["BAZARR_CONFIG_DIR"].strip())
for _subdirectory in ("", "backup", "cache", "config", "db", "log", "restore"):
    os.makedirs(os.path.join(_TEST_CONFIG_DIR, _subdirectory), exist_ok=True)

# Never clear an explicit lane directory: callers may deliberately share its
# database between pytest invocations. Unconfigured processes are isolated.
