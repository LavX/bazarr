# coding=utf-8
"""Read and cancel jobs through the legacy translator's authenticated jobs API."""
from __future__ import annotations

import re
import time
from datetime import datetime
from threading import Event, Thread
from urllib.parse import urlsplit

import requests

from ..services.auth import get_translator_auth_headers

_REQUEST_SECONDS = 5
_MAX_BODY = 8 * 1024 * 1024
_JOB_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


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
                parts = urlsplit(base)
                if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
                    return
                headers = get_translator_auth_headers(self._section.openrouter_encryption_key)
                with requests.Session() as session:
                    session.trust_env = False
                    adapter = _tracking_adapter(tracker)
                    session.mount("http://", adapter)
                    session.mount("https://", adapter)

                    def send(method, suffix="", *, params=None):
                        timeout = deadline - time.monotonic()
                        if timeout <= 0:
                            raise TimeoutError
                        with session.request(method, f"{base}/api/v1/jobs{suffix}", params=params, headers=headers,
                                             timeout=timeout, allow_redirects=False, stream=True) as response:
                            if method == "DELETE":
                                return None
                            if response.status_code != 200:
                                return None
                            body = bytearray()
                            for chunk in response.iter_content(chunk_size=65536):
                                body.extend(chunk)
                                if len(body) > _MAX_BODY or time.monotonic() >= deadline:
                                    return None
                            import json

                            data = json.loads(body)
                            return data if isinstance(data, dict) else None

                    answer = operation(send)
            except (OSError, ValueError, AttributeError, requests.RequestException):
                # The URL, headers, response and exception can all contain credentials.
                pass
            finally:
                tracker.release()
                done.set()

        self._request_thread = Thread(target=run, name="legacy-translator-sidecar", daemon=True)
        self._request_thread.start()
        if not done.wait(max(0, deadline - time.monotonic())):
            tracker.cut()
            return None
        self._request_thread = None
        return answer

    def active(self, seconds: float) -> bool | None:
        """Use authoritative counts, including jobs beyond the returned list."""
        def inspect(send):
            data = send("GET", params={"status": "processing", "limit": 1})
            if data is None:
                return None
            counts = [data.get(status) for status in ("queued", "processing")]
            if all(type(count) is int and count >= 0 for count in counts):
                return bool(sum(counts))
            return None

        return self._bounded(inspect, seconds)

    def cancel_before(self, cutoff: datetime, seconds: float, attempted: set) -> None:
        def cancel(send):
            for status in ("queued", "processing"):
                data = send("GET", params={"status": status, "limit": 1000})
                if not data or not isinstance(data.get("jobs"), list):
                    continue
                for row in data["jobs"]:
                    job_id = row.get("jobId") if isinstance(row, dict) else None
                    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id) or (job_id, status) in attempted:
                        continue
                    if not _eligible(row, job_id, status, cutoff):
                        continue
                    # The processing endpoint also deletes terminal jobs. Refresh
                    # the row as close to the cancellation as the API permits.
                    if status == "processing":
                        current = send("GET", f"/{job_id}")
                        if not current or not _eligible(current, job_id, status, cutoff):
                            continue
                    params = {"onlyQueued": "true"} if status == "queued" else None
                    send("DELETE", f"/{job_id}", params=params)
                    attempted.add((job_id, status))

        self._bounded(cancel, seconds)


def _eligible(row, job_id, status, cutoff):
    if row.get("jobId") != job_id or row.get("status") != status:
        return False
    try:
        created = datetime.fromisoformat(row["createdAt"])
        return created.tzinfo is not None and created < cutoff
    except (KeyError, TypeError, ValueError):
        return False
