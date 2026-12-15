# coding=utf-8
"""Inspect the legacy translator and cancel only jobs the API can safely spare if they started."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from enum import Enum, auto
from threading import Event, Thread
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from ..services.auth import get_translator_auth_headers

_REQUEST_SECONDS = 5
_MAX_BODY = 8 * 1024 * 1024
_JOB_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
# These published versions guarantee that onlyQueued retains started and finished jobs.
_QUEUED_ONLY_VERSIONS = ("2.0.0", "2.1.0", "2.1.1")


class Activity(Enum):
    IDLE = auto()
    BUSY = auto()
    UNREACHABLE = auto()
    UNVERIFIED = auto()


class LegacySidecar:
    def __init__(self, section):
        self._section = section
        self._request_thread = None

    def _bounded(self, operation, seconds):
        # The socket deadline also covers a response that keeps sending bytes.
        # A stalled DNS lookup must not accumulate threads or outlive the pass
        # with a late authenticated request.
        from provider_hub.endpoints import _SocketTracker, _tracking_adapter

        if seconds <= 0 or (self._request_thread and self._request_thread.is_alive()):
            return None
        deadline = time.monotonic() + min(seconds, _REQUEST_SECONDS)
        tracker, done = _SocketTracker(), Event()
        answer = None

        def run():
            nonlocal answer
            try:
                base = self._section.openrouter_url.strip().rstrip("/")
                if not base:
                    answer = Activity.UNREACHABLE
                    return
                parts = urlsplit(base)
                if (
                    parts.scheme not in ("http", "https")
                    or not parts.hostname
                    or parts.query
                    or parts.fragment
                ):
                    return
                headers = get_translator_auth_headers(
                    self._section.openrouter_encryption_key
                )
                with requests.Session() as session:
                    session.trust_env = False
                    adapter = _tracking_adapter(tracker)
                    session.mount("http://", adapter)
                    session.mount("https://", adapter)

                    def send(path, *, method="GET", params=None):
                        timeout = deadline - time.monotonic()
                        if timeout <= 0:
                            raise TimeoutError
                        with session.request(
                            method,
                            f"{base}{path}",
                            params=params,
                            headers=headers,
                            timeout=timeout,
                            allow_redirects=False,
                            stream=True,
                        ) as response:
                            if method == "DELETE" or response.status_code != 200:
                                return None
                            body = bytearray()
                            for chunk in response.iter_content(chunk_size=65536):
                                body.extend(chunk)
                                if (
                                    len(body) > _MAX_BODY
                                    or time.monotonic() >= deadline
                                ):
                                    return None
                            data = json.loads(body)
                            return data if isinstance(data, dict) else None

                    answer = operation(send)
            except requests.ConnectTimeout:
                # TCP connect timeout before any HTTP session was established means no sidecar answered.
                answer = Activity.UNREACHABLE
            except requests.ConnectionError as error:
                # A refused connection or failed name lookup is different from
                # an HTTP error, TLS failure, dropped reply or stalled response.
                cause = error.args[0] if error.args else None
                if isinstance(cause, MaxRetryError) and isinstance(
                    cause.reason, NewConnectionError
                ):
                    answer = Activity.UNREACHABLE
            except (OSError, ValueError, AttributeError, requests.RequestException):
                # The URL, headers, response and exception can all contain credentials.
                pass
            finally:
                tracker.release()
                done.set()

        self._request_thread = Thread(
            target=run, name="legacy-translator-sidecar", daemon=True
        )
        self._request_thread.start()
        if not done.wait(max(0, deadline - time.monotonic())):
            tracker.cut()
            return None
        self._request_thread = None
        return answer

    def activity(self, seconds: float) -> Activity:
        """Use the authenticated global counts, which include private UI jobs."""

        def inspect(send):
            data = send("/api/v1/config")
            queue = data.get("queueStatus") if data is not None else None
            if not isinstance(queue, dict):
                return Activity.UNVERIFIED
            counts = [queue.get(status) for status in ("queued", "processing")]
            if all(type(count) is int and count >= 0 for count in counts):
                return Activity.BUSY if any(counts) else Activity.IDLE
            return Activity.UNVERIFIED

        return self._bounded(inspect, seconds) or Activity.UNVERIFIED

    def cancel_queued_before(self, cutoff: datetime, seconds: float) -> None:
        def cancel(send):
            data = send("/api/v1/jobs", params={"status": "queued", "limit": 1000})
            if not data or not isinstance(data.get("jobs"), list):
                return
            eligible = [row["jobId"] for row in data["jobs"] if _eligible(row, cutoff)]
            # FastAPI serves this schema locally. The status route can spend the
            # entire pass waiting for a provider health check.
            if not eligible or not _supports_queued_only(send("/openapi.json")):
                return
            for job_id in eligible:
                send(
                    f"/api/v1/jobs/{job_id}",
                    method="DELETE",
                    params={"onlyQueued": "true"},
                )

        self._bounded(cancel, seconds)


def _supports_queued_only(schema):
    if schema is None:
        return False
    info = schema.get("info")
    if (
        not isinstance(info, dict)
        or info.get("title") != "AI Subtitle Translator"
        or info.get("version") not in _QUEUED_ONLY_VERSIONS
    ):
        return False
    try:
        parameters = schema["paths"]["/api/v1/jobs/{job_id}"]["delete"]["parameters"]
    except (KeyError, TypeError):
        return False
    return isinstance(parameters, list) and any(
        isinstance(param, dict)
        and param.get("name") == "onlyQueued"
        and param.get("in") == "query"
        for param in parameters
    )


def _eligible(row, cutoff):
    if not isinstance(row, dict) or row.get("status") != "queued":
        return False
    job_id = row.get("jobId")
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        return False
    try:
        created = datetime.fromisoformat(row["createdAt"])
        return created.tzinfo is not None and created < cutoff
    except (KeyError, TypeError, ValueError):
        return False
