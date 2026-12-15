# coding=utf-8

import os
import sys
import argparse

# The root launcher imports this module as bazarr.app.get_args before anything
# puts the bazarr/ directory on sys.path; main.py, as the subprocess entry
# script, gets that for free. Resolve our own tree so both entries work.
_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from utilities import package  # noqa: E402


def strtobool(val):
    """Convert a string representation of truth to true (1) or false (0).

    True values are 'y', 'yes', 't', 'true', 'on', and '1'; false values
    are 'n', 'no', 'f', 'false', 'off', and '0'.  Raises ValueError if
    'val' is anything else.
    """
    val = val.lower()
    if val in ("y", "yes", "t", "true", "on", "1"):
        return 1
    elif val in ("n", "no", "f", "false", "off", "0"):
        return 0
    else:
        raise ValueError(f"invalid truth value {val!r}")


no_update = os.environ.get("NO_UPDATE", "false").strip() == "true"
no_cli = os.environ.get("NO_CLI", "false").strip() == "true"
no_signalr = os.environ.get("NO_SIGNALR", "false").strip().lower() == "true"

parser = argparse.ArgumentParser()

parser.register("type", bool, strtobool)

# BAZARR_CONFIG_DIR sets the default configuration directory, and therefore the
# database, without a command line. The -c flag still wins where one is given.
#
# It exists because the directory is a shared resource: everything that imports
# app.config writes to the same sqlite file under it, so two test processes, or
# a test run beside a running instance from the same tree, silently operate on
# one database and delete each other's rows. Absent this variable the behaviour
# is exactly what it was.
config_dir = os.path.realpath(
    os.environ.get("BAZARR_CONFIG_DIR", "").strip()
    or os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", "data")
)
parser.add_argument(
    "-c",
    "--config",
    default=config_dir,
    type=str,
    metavar="DIR",
    dest="config_dir",
    help="Directory containing the configuration (default: %s)" % config_dir,
)
parser.add_argument(
    "-p",
    "--port",
    type=int,
    metavar="PORT",
    dest="port",
    help="Port number (default: 6767)",
)
if not no_update:
    parser.add_argument(
        "--no-update",
        default=False,
        type=bool,
        const=True,
        metavar="BOOL",
        nargs="?",
        help="Disable update functionality (default: False)",
    )
parser.add_argument(
    "--debug",
    default=False,
    type=bool,
    const=True,
    metavar="BOOL",
    nargs="?",
    help="Enable console debugging (default: False)",
)
parser.add_argument(
    "--release-update",
    default=False,
    type=bool,
    const=True,
    metavar="BOOL",
    nargs="?",
    help="Enable file based updater (default: False)",
)
parser.add_argument(
    "--dev",
    default=False,
    type=bool,
    const=True,
    metavar="BOOL",
    nargs="?",
    help="Enable developer mode (default: False)",
)
parser.add_argument(
    "--no-tasks",
    default=False,
    type=bool,
    const=True,
    metavar="BOOL",
    nargs="?",
    help="Disable all tasks (default: False)",
)
parser.add_argument(
    "--no-signalr",
    default=no_signalr,
    type=bool,
    const=True,
    metavar="BOOL",
    nargs="?",
    help="Disable SignalR connections to Sonarr and Radarr (default: False). "
    "Can also be set with the NO_SIGNALR=true environment variable.",
)
parser.add_argument(
    "--create-db-revision",
    default=False,
    type=bool,
    const=True,
    metavar="BOOL",
    nargs="?",
    help="Create a new database revision that will be used to migrate database",
)


if not no_cli:
    args = parser.parse_args()
    if no_update:
        args.no_update = True
    elif package.updates_are_externally_managed():
        # `updatemethod=External` in package_info. Applied here rather than in
        # init, because ensure_requirements(), check_if_new_update(), the
        # scheduled update job and the Updates settings section all read
        # args.no_update, and the first of them runs before init is imported.
        args.no_update = True
else:
    args = parser.parse_args(["-c", config_dir, "--no-update"])
