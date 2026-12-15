# coding=utf-8

import argparse
import os
import platform
import signal
import subprocess
import sys
import time

from bazarr.app.get_args import args
from bazarr.literals import (
    EXIT_PYTHON_UPGRADE_NEEDED,
    EXIT_NORMAL,
    FILE_RESTART,
    FILE_STOP,
    ENV_RESTARTFILE,
    ENV_STOPFILE,
    EXIT_INTERRUPT,
    EXIT_UNEXPECTED_ERROR,
)

# always flush print statements
sys.stdout.reconfigure(line_buffering=True)


def exit_program(status_code):
    print(f"Bazarr exited with status code {status_code}.")
    raise SystemExit(status_code)


def check_python_version():
    python_version = platform.python_version_tuple()
    minimum_py3_tuple = (3, 13, 0)
    minimum_py3_str = ".".join(str(i) for i in minimum_py3_tuple)

    if int(python_version[0]) < minimum_py3_tuple[0]:
        print(
            "Python " + minimum_py3_str + " or greater required. "
            "Current version is "
            + platform.python_version()
            + ". Please upgrade Python."
        )
        exit_program(EXIT_PYTHON_UPGRADE_NEEDED)
    elif int(python_version[0]) == 3 and int(python_version[1]) > 15:
        print(
            "Python version greater than 3.15.x is unsupported. Current version is "
            + platform.python_version()
            + ". Keep in mind that even if it works, you're on your own."
        )
    elif (
        int(python_version[0]) == minimum_py3_tuple[0]
        and int(python_version[1]) < minimum_py3_tuple[1]
    ) or (int(python_version[0]) != minimum_py3_tuple[0]):
        print(
            "Python " + minimum_py3_str + " or greater required. "
            "Current version is "
            + platform.python_version()
            + ". Please upgrade Python."
        )
        exit_program(EXIT_PYTHON_UPGRADE_NEEDED)


def get_python_path():
    if sys.platform == "darwin":
        # Do not run Python from within macOS framework bundle.
        python_bundle_path = os.path.join(
            sys.base_exec_prefix,
            "Resources",
            "Python.app",
            "Contents",
            "MacOS",
            "Python",
        )
        if os.path.exists(python_bundle_path):
            import tempfile

            python_path = os.path.join(tempfile.mkdtemp(), "python")
            os.symlink(python_bundle_path, python_path)

            return python_path

    return sys.executable


check_python_version()

dir_name = os.path.dirname(__file__)


_BOOL_VALUES = {
    "y": "true",
    "yes": "true",
    "t": "true",
    "true": "true",
    "on": "true",
    "1": "true",
    "n": "false",
    "no": "false",
    "f": "false",
    "false": "false",
    "off": "false",
    "0": "false",
}
_BOOL_FLAGS = (
    ("--no-update", "no_update"),
    ("--debug", "debug"),
    ("--release-update", "release_update"),
    ("--dev", "dev"),
    ("--no-tasks", "no_tasks"),
    ("--no-signalr", "no_signalr"),
    ("--create-db-revision", "create_db_revision"),
)


class _StrictArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _parse_bool_arg(value):
    norm = _BOOL_VALUES.get(str(value).lower())
    if norm is None:
        raise argparse.ArgumentTypeError(f"invalid truth value {value!r}")
    return norm


def _build_child_arg_parser(*, no_update=False):
    parser = _StrictArgumentParser(add_help=False, allow_abbrev=True)
    parser.add_argument("-h", "--help", action="store_true", default=argparse.SUPPRESS)
    parser.add_argument(
        "-c", "--config", type=str, dest="config_dir", default=argparse.SUPPRESS
    )
    parser.add_argument(
        "-p", "--port", type=int, dest="port", default=argparse.SUPPRESS
    )
    for flag, dest in _BOOL_FLAGS:
        if no_update and flag == "--no-update":
            continue
        parser.add_argument(
            flag,
            dest=dest,
            type=_parse_bool_arg,
            const="true",
            nargs="?",
            default=argparse.SUPPRESS,
        )
    return parser


_CHILD_ARG_PARSER_DEFAULT = _build_child_arg_parser(no_update=False)
_CHILD_ARG_PARSER_NO_UPDATE = _build_child_arg_parser(no_update=True)


def _sanitized_child_args(argv):
    """Validate Bazarr CLI arguments, routing --config via BAZARR_CONFIG_DIR."""
    no_update = os.environ.get("NO_UPDATE", "false").strip() == "true"
    parser = _CHILD_ARG_PARSER_NO_UPDATE if no_update else _CHILD_ARG_PARSER_DEFAULT
    parsed = parser.parse_args(list(argv))
    values = vars(parsed)
    cleaned = []
    config_dir = None
    if values.get("help"):
        cleaned.append("--help")
    if "config_dir" in values:
        config_dir = os.path.abspath(values["config_dir"])
    if "port" in values:
        cleaned.extend(["--port", str(int(values["port"]))])
    for flag, dest in _BOOL_FLAGS:
        if dest in values:
            if values[dest] == "true":
                cleaned.append(flag)
            else:
                cleaned.extend([flag, "false"])
    return cleaned, config_dir


def start_bazarr():
    child_args, config_dir = _sanitized_child_args(sys.argv[1:])
    child_env = dict(os.environ)
    if config_dir is not None:
        child_env["BAZARR_CONFIG_DIR"] = config_dir
    script = [
        get_python_path(),
        "-u",
        os.path.normcase(os.path.join(dir_name, "bazarr", "main.py")),
    ] + child_args
    ep = subprocess.Popen(
        script, stdout=None, stderr=None, stdin=subprocess.DEVNULL, env=child_env
    )
    print(f"Bazarr starting child process with PID {ep.pid}...")
    return ep


def terminate_child(timeout=30):
    global child_process
    print(f"Terminating child process with PID {child_process.pid}")
    if child_process.poll() is None:
        child_process.terminate()
        try:
            child_process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f"Child process did not exit within {timeout}s, sending SIGKILL")
            child_process.kill()
            child_process.wait()


def get_stop_status_code(input_file):
    try:
        with open(input_file, "r") as file:
            # read status code from file, if it exists
            line = file.readline()
            try:
                status_code = int(line)
            except (ValueError, TypeError):
                status_code = EXIT_NORMAL
            file.close()
    except Exception:
        status_code = EXIT_NORMAL
    return status_code


def check_status():
    global child_process
    if os.path.exists(stop_file):
        status_code = get_stop_status_code(stop_file)
        try:
            print("Deleting stop file...")
            os.remove(stop_file)
        except Exception:
            print("Unable to delete stop file.")
        finally:
            terminate_child()
            exit_program(status_code)

    if os.path.exists(restart_file):
        try:
            print("Deleting restart file...")
            os.remove(restart_file)
        except Exception:
            print("Unable to delete restart file.")
        terminate_child()
        print("Bazarr is restarting...")
        child_process = start_bazarr()
        return

    if not is_process_running(child_process):
        print("Bazarr child process has stopped unexpectedly. Shutting down...")
        exit_program(EXIT_UNEXPECTED_ERROR)


def is_process_running(child_process):
    status = child_process.poll()
    # status is exit code if process has stopped, or None if it's still running
    return status is None


def interrupt_handler(signum, frame):
    # catch and ignore keyboard interrupt Ctrl-C
    # the child process Server object will catch SIGINT and perform an orderly shutdown
    global interrupted
    if not interrupted:
        # ignore user hammering Ctrl-C; we heard you the first time!
        interrupted = True
        print("Handling keyboard interrupt...")
    else:
        if not is_process_running(child_process):
            # this will be caught by the main loop below
            raise SystemExit(EXIT_INTERRUPT)


def sigterm_handler(signum, frame):
    global interrupted
    if not interrupted:
        interrupted = True
        print("Received SIGTERM, forwarding to child process and shutting down...")
        terminate_child()
        exit_program(EXIT_NORMAL)


if __name__ == "__main__":
    interrupted = False
    signal.signal(signal.SIGINT, interrupt_handler)
    signal.signal(signal.SIGTERM, sigterm_handler)
    restart_file = os.path.join(args.config_dir, FILE_RESTART)
    stop_file = os.path.join(args.config_dir, FILE_STOP)
    os.environ[ENV_STOPFILE] = stop_file
    os.environ[ENV_RESTARTFILE] = restart_file

    # Cleanup leftover files
    try:
        os.remove(restart_file)
    except FileNotFoundError:
        pass

    try:
        os.remove(stop_file)
    except FileNotFoundError:
        pass

    # Initial start of main bazarr process
    child_process = start_bazarr()

    # Keep the script running forever until stop is requested through term, special files or keyboard interrupt
    while True:
        check_status()
        try:
            time.sleep(5)
        except SystemExit:
            raise
        except (KeyboardInterrupt, ChildProcessError):
            # this code should never be reached, if signal handling is working properly
            print("Bazarr exited main script file via keyboard interrupt.")
            exit_program(EXIT_INTERRUPT)
