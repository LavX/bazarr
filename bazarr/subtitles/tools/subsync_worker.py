# coding=utf-8

"""Standalone ffsubsync worker executed in a separate process.

Running ffsubsync out-of-process isolates native crashes and memory bloat from
the main Bazarr daemon and keeps CPU-heavy alignment from holding the main GIL.

Protocol:
  stdin:  one JSON object {"args": [...ffsubsync cli args...], "log_level": int}
  stdout: JSON lines {"type": "progress", "processed": float, "total": float|None}
                     {"type": "result", "result": {...}}
                     {"type": "error", "message": str}
  stderr: JSON lines {"name": str, "levelno": int, "msg": str} for each log record

This module must not import anything from Bazarr's ``app`` package so it never
triggers config loading or database initialization.
"""

import json
import logging
import os
import sys
import traceback

_bazarr_dir = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
for _extra_path in (
    os.path.join(_bazarr_dir, ".."),
    os.path.join(_bazarr_dir, "..", "libs"),
    os.path.join(_bazarr_dir, "..", "custom_libs"),
):
    if os.path.isdir(_extra_path) and _extra_path not in sys.path:
        sys.path.insert(0, _extra_path)

_stdout = sys.stdout


def _json_default(value):
    if hasattr(value, "item"):
        return value.item()
    return str(value)


def _emit(message):
    _stdout.write(json.dumps(message, default=_json_default) + "\n")
    _stdout.flush()


class _JsonStderrHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg = f"{msg}\n{''.join(traceback.format_exception(*record.exc_info))}"
            sys.stderr.write(
                json.dumps({"name": record.name, "levelno": record.levelno, "msg": msg})
                + "\n"
            )
            sys.stderr.flush()
        except Exception:
            pass


def _on_progress(info):
    _emit(
        {
            "type": "progress",
            "processed": getattr(info, "processed_seconds", None),
            "total": getattr(info, "total_seconds", None),
        }
    )


def main():
    if hasattr(os, "nice"):
        try:
            os.nice(10)
        except OSError:
            pass

    # ffsubsync or its dependencies may print to stdout; reserve original stdout
    # exclusively for the JSON line protocol.
    sys.stdout = sys.stderr

    try:
        raw_input = sys.stdin.read()
        payload = json.loads(raw_input)
        cli_args = payload["args"]
        if not isinstance(cli_args, list) or not all(
            isinstance(arg, str) for arg in cli_args
        ):
            raise ValueError("Worker payload 'args' must be a list of strings")
        log_level = int(payload.get("log_level", logging.INFO))
    except Exception as exc:
        _emit({"type": "error", "message": f"Invalid worker payload: {exc}"})
        return 1

    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.addHandler(_JsonStderrHandler())
    root.setLevel(log_level)

    try:
        from ffsubsync.ffsubsync import make_parser, run

        # ffsubsync calls logging.basicConfig() at import time; keep only our
        # structured stderr handler so logs are forwarded cleanly to the parent.
        for handler in list(root.handlers):
            if not isinstance(handler, _JsonStderrHandler):
                root.removeHandler(handler)
        for name in (
            "ffsubsync.subtitle_parser",
            "ffsubsync.speech_transformers",
            "ffsubsync.ffsubsync",
            "ffsubsync.aligners",
        ):
            logging.getLogger(name).setLevel(log_level)

        parsed_args = make_parser().parse_args(args=cli_args)
        result = run(parsed_args, progress_handler=_on_progress)
    except SystemExit as exc:
        _emit(
            {
                "type": "error",
                "message": f"ffsubsync arguments parsing failed (exit code {exc.code})",
            }
        )
        return 1
    except BaseException:
        _emit({"type": "error", "message": traceback.format_exc()})
        return 1

    _emit({"type": "result", "result": result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
