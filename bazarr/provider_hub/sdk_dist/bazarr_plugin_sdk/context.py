"""The object a plugin method receives for one request.

Everything a plugin reports to the host goes through it: progress, a
keep-alive that says the request is still making headway, holds on spending,
usage, checkpoints and generic host capability calls. The host calls
(:meth:`reserve`, :meth:`usage`, :meth:`checkpoint`, :meth:`host_call`) return
only once the host has acknowledged the call, so a plugin can send a paid
request knowing the hold exists.

Each host call has two forms with the same behavior: a coroutine for
``async def`` methods, and a ``_sync`` twin for plain methods, which the
runner executes on a worker thread.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time

from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TypeVar

from ._protocol.worker_channel import HostCallFailed, Operation, OperationCancelled
from ._grace import Grace
from ._scrub import channel_secrets, scrub
from .errors import CANCELLED, ERROR_CODES, INTERNAL, INVALID_CONFIG, TIMEOUT, PluginError
from .spillover import SpilloverError, pack_fields, unpack_fields

T = TypeVar("T")

# Where the launcher puts a plugin's folders. The host sets these in the worker's environment.
ENV_DATA_DIR = "BAZARR_PLUGIN_DATA_DIR"
ENV_TEMP_DIR = "BAZARR_PLUGIN_TEMP_DIR"
ENV_ARTIFACTS_DIR = "BAZARR_PLUGIN_ARTIFACTS_DIR"

# Progress reports closer together than this are dropped, except the final one.
PROGRESS_MIN_INTERVAL = 0.1

# Default seconds a host call waits for its acknowledgement when no timeout or deadline applies.
HOST_CALL_TIMEOUT = 60.0
# Keep every computed wait safely inside the platform's Event.wait ceiling.
_MAX_HOST_CALL_TIMEOUT = threading.TIMEOUT_MAX / 2.0


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None


class PluginContext:
    """Per-request context. The runner builds it; a plugin never constructs one."""

    def __init__(
        self,
        operation: Operation,
        *,
        kind_api: str,
        heartbeat_interval: float,
        budget: float | None = None,
        logger: logging.Logger | None = None,
        grace: Grace | None = None,
    ) -> None:
        # The wire-level operation. Not part of the plugin API.
        self._operation = operation
        # The budget for what happens after a cancel; set by the runner.
        self._grace = grace
        # Monotonic deadline derived from the request's relative ``deadline_ms``, if supplied.
        self._deadline = _operation_deadline(operation)
        self.op = operation.op
        self.kind_api = kind_api
        # Seconds between keep-alives the host expects while a request makes progress.
        self.heartbeat_interval = heartbeat_interval
        # What a paid ``test`` may spend. A translate request's budget travels in the request.
        self.budget = budget
        self.data_dir = _env_path(ENV_DATA_DIR)
        self.temp_dir = _env_path(ENV_TEMP_DIR)
        self.artifacts_dir = _env_path(ENV_ARTIFACTS_DIR)
        self.logger = logger or logging.getLogger("bazarr_plugin_sdk.plugin")
        # Set when the host cancels this request. For ``async def`` methods only;
        # plain methods read ``is_cancelled``.
        self.cancelled = asyncio.Event()
        self._last_progress = 0.0

    # cancel

    @property
    def is_cancelled(self) -> bool:
        """True once the host has cancelled this request. Safe to read from any thread."""
        return self._operation.cancelled.is_set()

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            raise PluginError(CANCELLED, "the host cancelled this request")

    # one-way reports

    def progress(self, done: int, total: int, message: str = "") -> None:
        """Report how far the request is. Dropped after a cancel. Thread-safe."""
        if self.is_cancelled:
            return
        total = max(int(total), 0)
        done = int(done)
        now = time.monotonic()
        if done < total and now - self._last_progress < PROGRESS_MIN_INTERVAL:
            return
        self._last_progress = now
        fraction = min(1.0, done / total) if total else None
        # Scrub the whole message, then cut it: a secret across the cut must not leave a prefix.
        text = scrub(str(message), channel_secrets(self._operation))[:500]
        # A lone surrogate cannot be sent as UTF-8; it becomes a question mark instead of an error.
        text = text.encode("utf-8", "replace").decode("utf-8")
        self._operation.progress(fraction=fraction, message=text or None, data={"done": done, "total": total})

    def heartbeat(self) -> None:
        """Say the request is alive and making headway. Call it at least once per interval."""
        if self.is_cancelled:
            return
        self._operation.progress()

    # host calls, blocking form

    def reserve_sync(self, amount: float, model: str) -> str | None:
        """Record the worst-case charge of a paid call before it is sent.

        Returns the hold's id once the host has stored it. After the host has
        cancelled the request this raises ``PluginError("cancelled")``, so a
        cancelled request starts no new spending.
        """
        self.raise_if_cancelled()
        result = self._call("reserve", {"amount": _money(amount, "amount"), "model": str(model)}, cancellable=True)
        hold = result.get("hold")
        return hold if isinstance(hold, str) else None

    def usage_sync(self, tokens: int, cost: float, model: str, reservations: Sequence[str] = ()) -> None:
        """Settle ``reservations`` against what a call actually used.

        Still allowed after a cancel: a call already sent has spent its money
        and the host needs the true figure.
        """
        self._call(
            "usage",
            {
                "tokens": int(tokens),
                "cost": _money(cost, "cost"),
                "model": str(model),
                "reservations": [str(r) for r in reservations],
            },
            cancellable=False,
        )

    def host_call_sync(
        self,
        name: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
        cancellable: bool = True,
    ) -> dict[str, Any]:
        """Call a host capability and wait for its acknowledgement.

        When ``timeout`` is omitted, waits up to the remaining operation deadline
        or :data:`HOST_CALL_TIMEOUT` when the request carries no deadline. When
        supplied, ``timeout`` is not capped at :data:`HOST_CALL_TIMEOUT`, but is
        still bounded by the remaining operation deadline.
        """
        if not isinstance(name, str) or not name:
            raise ValueError("host call name must be a non-empty string")
        if not isinstance(params, Mapping):
            raise TypeError("params must be a mapping")
        if timeout is not None:
            timeout = _timeout(timeout)
        if cancellable:
            self.raise_if_cancelled()
        return self._call(
            name,
            dict(params),
            cancellable=cancellable,
            timeout=timeout,
            respect_deadline=not (self.is_cancelled and not cancellable),
        )

    def checkpoint_sync(self, data: dict[str, Any]) -> None:
        """Store resumable state. Returns once the host has stored it."""
        self.raise_if_cancelled()
        self._call("checkpoint", {"data": data}, cancellable=False)

    # host calls, awaitable form

    async def host_call(
        self,
        name: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
        cancellable: bool = True,
    ) -> dict[str, Any]:
        """Awaitable form of :meth:`host_call_sync`."""
        return await self._offload(
            partial(self.host_call_sync, name, params, timeout=timeout, cancellable=cancellable)
        )

    async def reserve(self, amount: float, model: str) -> str | None:
        return await self._offload(self.reserve_sync, amount, model)

    async def usage(self, tokens: int, cost: float, model: str, reservations: Sequence[str] = ()) -> None:
        await self._offload(self.usage_sync, tokens, cost, model, reservations)

    async def checkpoint(self, data: dict[str, Any]) -> None:
        await self._offload(self.checkpoint_sync, data)

    async def _offload(self, func: Callable[..., T], *args: Any) -> T:
        return await asyncio.get_running_loop().run_in_executor(None, func, *args)

    def _remaining_deadline(self) -> float | None:
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - time.monotonic())

    @property
    def remaining_deadline(self) -> float | None:
        """Seconds remaining until this request's deadline, or ``None`` if unbounded."""
        return self._remaining_deadline()

    def _call(
        self,
        name: str,
        params: dict[str, Any],
        *,
        cancellable: bool,
        timeout: float | None = HOST_CALL_TIMEOUT,
        respect_deadline: bool = False,
    ) -> dict[str, Any]:
        """A host call. A cancellable one gives up when the host cancels the request; a settle
        (usage) or a store (checkpoint) that has gone out is waited for."""
        cancelled = self.is_cancelled
        remaining = self._remaining_deadline() if (respect_deadline and not (cancelled and not cancellable)) else None
        if timeout is None:
            resolved = remaining if remaining is not None else HOST_CALL_TIMEOUT
        else:
            resolved = _timeout(timeout)
            if remaining is not None:
                resolved = min(resolved, remaining)
        if self._grace is not None and cancelled:
            # A settle or a store still goes out after a cancel, but the reply to the host
            # does not wait for its ack longer than the budget for everything after a cancel.
            self._grace.start()
            resolved = min(resolved, max(self._grace.remaining(), 0.05))
        elif remaining is not None and resolved <= 0.0:
            raise PluginError(
                TIMEOUT,
                f"operation deadline expired before host call {name}",
            )
        resolved = min(resolved, _MAX_HOST_CALL_TIMEOUT)
        wire_params = _pack_host_call_params(self.temp_dir, name, params)
        try:
            reply = self._operation.call(name, wire_params, timeout=resolved, cancellable=cancellable)
        except OperationCancelled:
            raise PluginError(CANCELLED, "the host cancelled this request") from None
        except HostCallFailed as failure:
            code = failure.code if failure.code in ERROR_CODES else INTERNAL
            reason = None if code == failure.code else failure.code
            raise PluginError(code, failure.message, reason=reason) from None
        if self.temp_dir is not None and isinstance(reply, Mapping):
            try:
                return unpack_fields(self.temp_dir, reply)
            except SpilloverError as error:
                raise PluginError(
                    INVALID_CONFIG if error.code == "invalid" else INTERNAL,
                    str(error),
                    reason=error.code,
                ) from None
        return reply


def _pack_host_call_params(temp_dir: Path | None, name: str, params: dict[str, Any]) -> dict[str, Any]:
    if temp_dir is None or not isinstance(params, Mapping):
        return params
    try:
        if name == "host.ai_transform.v1":
            return pack_fields(
                temp_dir,
                params,
                file_key="payload_file",
                keys=("lines",),
                prefix="ai_transform",
            )
        if name == "host.plugins.v1" and isinstance(params.get("request"), Mapping):
            packed_request = pack_fields(
                temp_dir,
                params["request"],
                file_key="content_file",
                keys=("content_b64", "srt_b64", "content"),
                prefix="plugin_req",
            )
            return {**params, "request": packed_request}
        return pack_fields(
            temp_dir,
            params,
            file_key="content_file",
            keys=("content_b64", "srt_b64", "content"),
            prefix="host_call",
        )
    except SpilloverError as error:
        raise PluginError(
            INVALID_CONFIG if error.code == "invalid" else INTERNAL,
            str(error),
            reason=error.code,
        ) from None


def _money(value: Any, name: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be a finite number, zero or more")
    return number


def _timeout(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("timeout must be a finite positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("timeout must be a finite positive number")
    return number


def _operation_deadline(operation: Any) -> float | None:
    deadline_ms = getattr(operation, "deadline_ms", None)
    if isinstance(deadline_ms, bool) or not isinstance(deadline_ms, (int, float)):
        return None
    if not math.isfinite(deadline_ms):
        return None
    return time.monotonic() + max(0.0, float(deadline_ms) / 1000.0)


__all__ = ["ENV_ARTIFACTS_DIR", "ENV_DATA_DIR", "ENV_TEMP_DIR", "HOST_CALL_TIMEOUT", "PROGRESS_MIN_INTERVAL", "PluginContext"]
