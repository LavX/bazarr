# coding=utf-8

import base64
from collections import deque
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from shutil import which
from threading import Event, Thread
from urllib.parse import urlsplit

import requests

from app.config import settings
from app.get_args import args
from app.jobs_queue import JobCancelled, jobs_queue
from subtitles.tools.subsync_engines import (
    MissingSyncEngineError,
    SyncEngineDeclinedError,
    SyncEngineUnavailableError,
)

# A hung process would hold one of the concurrent sync slots forever.
LAPSE_TIMEOUT = 3600
# What LAPSE_PROGRESS=1 prints on stderr, e.g. "Listening to the audio 40%".
PROGRESS = re.compile(r"(.+) (\d+)%")
_STDERR_TAIL_LIMIT = 20
_STDERR_REPORT_LINES = 5


def validate_lapse_url(url):
    """Validate and normalize a LAPSE service URL."""
    cleaned = (url or "").strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid LAPSE URL: {url!r}")
    return cleaned


def lapse_availability(url=None, path=None):
    """Return non-blocking availability info for the LAPSE sync engine."""
    configured_url = (
        getattr(settings.subsync, "lapse_url", "") if url is None else url
    ) or ""
    configured_url = str(configured_url).strip()
    if configured_url:
        try:
            normalized = validate_lapse_url(configured_url)
        except ValueError as exc:
            return {
                "available": False,
                "mode": "remote",
                "target": configured_url,
                "reason": str(exc),
            }
        return {
            "available": True,
            "mode": "remote",
            "target": normalized,
            "reason": "",
        }

    configured_path = (
        getattr(settings.subsync, "lapse_path", "") if path is None else path
    ) or ""
    configured_path = str(configured_path).strip()
    exe = which(configured_path or "lapse")
    if exe:
        return {
            "available": True,
            "mode": "local",
            "target": exe,
            "reason": "",
        }
    return {
        "available": False,
        "mode": "unconfigured",
        "target": configured_path or "lapse",
        "reason": f"LAPSE executable not found ({configured_path or 'lapse is not in PATH'})",
    }


def _lapse_session():
    session = requests.Session()
    # LAPSE runs as a local or LAN/Docker companion service; bypass outbound
    # proxy environment variables so sidecar traffic stays direct.
    session.trust_env = False
    return session


def check_lapse(url="", path=""):
    """Verify connectivity or executable health for LAPSE and return its version."""
    cleaned_url = (url or "").strip()
    if cleaned_url:
        try:
            normalized = validate_lapse_url(cleaned_url)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            with _lapse_session() as session:
                response = session.get(f"{normalized}/api/version", timeout=10)
                response.raise_for_status()
                payload = response.json()
            version = payload["version"] if isinstance(payload, dict) else None
            if not isinstance(version, str) or not version.strip():
                raise ValueError("missing version in response")
            return version.strip()
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                f"Could not get the version from {cleaned_url}: {exc}"
            ) from exc

    cleaned_path = (path or "").strip()
    exe = which(cleaned_path or "lapse")
    if not exe:
        raise RuntimeError(
            f"LAPSE executable not found ({cleaned_path or 'lapse is not in PATH'})"
        )
    try:
        completed = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        return completed.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not run {exe} --version: {exc}") from exc


def _is_job_cancelled(job, cancel_event):
    return cancel_event.is_set() or (
        job is not None and getattr(job, "cancelled", False)
    )


def _job_cancel_state(job_id):
    job = jobs_queue.get_job(job_id) if job_id is not None else None
    cancel_event = getattr(job, "cancel_event", None) or Event()
    return job, cancel_event


def _terminate_process(process, grace_seconds=2.0):
    """Terminate a LAPSE subprocess (and its process group on POSIX) cleanly."""
    if process.poll() is not None:
        return
    if sys.platform != "win32":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except OSError:
                pass
    else:
        try:
            process.terminate()
        except OSError:
            pass

    try:
        process.wait(timeout=grace_seconds)
        return
    except subprocess.TimeoutExpired:
        pass

    if sys.platform != "win32":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except OSError:
                pass
    else:
        try:
            process.kill()
        except OSError:
            pass


def _read_stderr(stream, progress_callback, errors):
    if stream is None:
        return
    for raw_line in stream:
        line = raw_line.strip()
        if not line:
            continue
        progress = PROGRESS.fullmatch(line)
        if progress:
            if progress_callback is not None:
                progress_callback(progress.group(1), int(progress.group(2)))
        else:
            errors.append(line)


def _encode_file_base64(path):
    with open(path, "rb") as handle:
        return base64.b64encode(handle.read()).decode("ascii")


def _cleanup_output(output_path):
    path_str = str(output_path)
    if os.path.isfile(path_str):
        try:
            os.remove(path_str)
        except OSError:
            pass


def _parse_stdout_json(stdout):
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        parsed = json.loads(lines[-1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _run_local_command(command, job_id, progress_callback, timeout):
    job, cancel_event = _job_cancel_state(job_id)
    if _is_job_cancelled(job, cancel_event):
        raise JobCancelled(job_id=job_id)

    popen_kwargs = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        )
    else:
        popen_kwargs["start_new_session"] = True

    # HOME is not always writable in containers; Bazarr's config directory is.
    env = {
        "LAPSE_CACHE": os.path.join(args.config_dir, "cache", "lapse"),
        **os.environ,
        "LAPSE_PROGRESS": "1",
    }
    errors = deque(maxlen=_STDERR_TAIL_LIMIT)
    deadline = time.monotonic() + float(timeout)

    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **popen_kwargs,
    )
    reader = Thread(
        target=_read_stderr,
        args=(process.stderr, progress_callback, errors),
        daemon=True,
    )
    reader.start()

    timed_out = False
    cancelled = False
    stdout_text = ""
    try:
        while process.poll() is None:
            if _is_job_cancelled(job, cancel_event):
                cancelled = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            cancel_event.wait(timeout=min(0.2, remaining))

        if not cancelled and _is_job_cancelled(job, cancel_event):
            cancelled = True
    finally:
        if process.poll() is None:
            _terminate_process(process)
        returncode = process.wait()
        reader.join(timeout=5)
        if process.stdout is not None:
            try:
                stdout_text = process.stdout.read()
            except OSError:
                stdout_text = ""
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    if cancelled:
        raise JobCancelled(job_id=job_id)
    if timed_out:
        raise TimeoutError(f"LAPSE did not finish within {timeout} seconds")

    stderr_tail = "\n".join(list(errors)[-_STDERR_REPORT_LINES:])
    return returncode, stdout_text, stderr_tail


def _run_local(
    exe, source, srt_path, output_path, options, job_id, progress_callback, timeout
):
    command = [
        exe,
        source,
        srt_path,
        "--output",
        str(output_path),
        "--no-backup",
        "--no-sidecar",
        "--json",
    ]
    if options.get("no_embedded"):
        command.append("--no-embedded")
    if options.get("audio_track") is not None:
        command.extend(["--audio-track", str(options["audio_track"])])
    if options.get("sub_track") is not None:
        command.extend(["--sub-track", str(options["sub_track"])])
    logging.debug("BAZARR running LAPSE: %s", command)

    returncode, stdout, stderr = _run_local_command(
        command, job_id, progress_callback, timeout
    )
    result = _parse_stdout_json(stdout)
    # Exit codes 2 and 3 mean LAPSE declined (nothing or unsure), not a crash.
    if returncode not in (0, 2, 3) or result is None:
        detail = f" {stderr.strip()}" if stderr.strip() else ""
        raise RuntimeError(f"LAPSE exited with code {returncode}.{detail}")
    return result


def _run_remote(
    url,
    source,
    video_path,
    srt_path,
    output_path,
    options,
    job_id,
    progress_callback,
    timeout,
):
    job, cancel_event = _job_cancel_state(job_id)
    if _is_job_cancelled(job, cancel_event):
        raise JobCancelled(job_id=job_id)

    payload = {
        "video": video_path,
        "subtitle": _encode_file_base64(srt_path),
        "filename": os.path.basename(srt_path),
        "reference": None,
        "reference_filename": None,
        "no_embedded": bool(options.get("no_embedded", False)),
        "audio_track": options.get("audio_track"),
        "sub_track": options.get("sub_track"),
    }
    if source != video_path:
        payload.update(
            video=None,
            reference=_encode_file_base64(source),
            reference_filename=os.path.basename(source),
        )

    deadline = time.monotonic() + float(timeout)
    with _lapse_session() as session:
        try:
            # LAPSE sends an empty heartbeat line every second while working, so
            # 30s without bytes indicates the remote process stalled or vanished.
            response = session.post(
                f"{url}/api/sync", json=payload, stream=True, timeout=(10, 30)
            )
        except requests.ConnectionError as exc:
            raise SyncEngineUnavailableError(
                "lapse", f"LAPSE service at {url} could not be reached: {exc}"
            ) from exc

        with response:
            if response.status_code == 404:
                raise RuntimeError(
                    "LAPSE could not find the video. Mount your media in the LAPSE "
                    "container at the same path as in Bazarr."
                )
            if not response.ok:
                raise RuntimeError(
                    f"LAPSE answered {response.status_code}: {response.text[:300]}"
                )

            for line in response.iter_lines():
                if _is_job_cancelled(job, cancel_event):
                    raise JobCancelled(job_id=job_id)
                if time.monotonic() > deadline:
                    raise TimeoutError(f"LAPSE did not finish within {timeout} seconds")
                if not line:
                    continue
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise RuntimeError("LAPSE returned an unexpected response payload")
                if "error" in message:
                    raise RuntimeError(str(message["error"]))
                if "progress" in message:
                    if progress_callback is not None:
                        progress_callback(
                            str(message.get("phase") or "Synchronizing"),
                            int(message["progress"]),
                        )
                    continue
                done = message.get("done")
                if not isinstance(done, dict):
                    raise RuntimeError("LAPSE finished without a verdict payload")
                if done.get("verdict") == "solid" and message.get("subtitle"):
                    with open(output_path, "wb") as handle:
                        handle.write(base64.b64decode(message["subtitle"]))
                return done

    raise RuntimeError("The connection to LAPSE closed before it sent a result")


def _extract_numeric(result, key):
    value = result.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"LAPSE result missing numeric '{key}'")
    return float(value)


def _normalize_lapse_result(result, output_path):
    verdict = result.get("verdict") if isinstance(result, dict) else None
    if verdict != "solid" or not os.path.isfile(str(output_path)):
        _cleanup_output(output_path)
        why = (
            f"{verdict or 'unknown'}: "
            f"{(result.get('why') if isinstance(result, dict) else None) or 'nothing to change'}"
        )
        raise SyncEngineDeclinedError(
            "lapse", f"LAPSE left subtitles untouched ({why})."
        )

    try:
        offset_ms = _extract_numeric(result, "offset_ms")
        ratio = _extract_numeric(result, "ratio")
    except ValueError as exc:
        _cleanup_output(output_path)
        raise RuntimeError(str(exc)) from exc

    raw_parts = result.get("parts")
    parts = (
        int(raw_parts)
        if isinstance(raw_parts, int)
        and not isinstance(raw_parts, bool)
        and raw_parts > 0
        else 1
    )

    return {
        "sync_was_successful": True,
        "offset_seconds": offset_ms / 1000.0,
        "framerate_scale_factor": ratio,
        "lapse_verdict": verdict,
        "lapse_mode": result.get("mode"),
        "lapse_sigma": result.get("sigma"),
        "lapse_parts": parts,
    }


def run_lapse(
    *,
    video_path,
    source,
    srt_path,
    output_path,
    options,
    job_id=None,
    progress_callback=None,
    url=None,
    path=None,
    timeout=None,
):
    """Run LAPSE locally or against a remote LAPSE service and normalize the result."""
    effective_timeout = LAPSE_TIMEOUT if timeout is None else timeout
    configured_url = (
        getattr(settings.subsync, "lapse_url", "") if url is None else url
    ) or ""
    configured_url = str(configured_url).strip()

    configured_path = (
        getattr(settings.subsync, "lapse_path", "") if path is None else path
    ) or ""
    configured_path = str(configured_path).strip()

    # LAPSE only writes an output when it is sure; never pick up a stale file.
    _cleanup_output(output_path)

    if configured_url:
        try:
            normalized_url = validate_lapse_url(configured_url)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        raw = _run_remote(
            normalized_url,
            source,
            video_path,
            srt_path,
            output_path,
            options,
            job_id,
            progress_callback,
            effective_timeout,
        )
    else:
        exe = which(configured_path or "lapse")
        if not exe:
            raise MissingSyncEngineError(
                "lapse",
                f"LAPSE executable not found ({configured_path or 'lapse is not in PATH'})",
            )
        raw = _run_local(
            exe,
            source,
            srt_path,
            output_path,
            options,
            job_id,
            progress_callback,
            effective_timeout,
        )

    return _normalize_lapse_result(raw, output_path)
