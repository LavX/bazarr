# coding=utf-8
"""Run synchronous subtitle provider clients in the resident worker pool."""

import atexit
import threading

from .runtime.pool import PoolLimits, WorkerPool
from .worker import _client_gone


_lock = threading.Lock()
_pool = None


def provider_worker_pool() -> WorkerPool:
    from app.config import settings
    from app.get_args import args

    global _pool
    with _lock:
        if _pool is None:
            _pool = WorkerPool(
                PoolLimits(
                    max_resident=settings.general.provider_hub_max_resident_workers
                ),
                config_dir=args.config_dir,
            )
            atexit.register(_pool.close)
        return _pool


class ProviderRuntime:
    """Keep the worker client's admission and sandbox checks on its request path."""

    recycle_needed = False

    def __init__(self, client):
        self.client = client
        client.resident_pool_managed = True

    @property
    def process(self):
        return self.client.process

    @property
    def exit_code(self):
        return getattr(self.process, "returncode", None)

    @property
    def in_flight(self):
        # A reply can have left the transport before ordinary lookup publishes
        # its throttle/discard. An idle stop would discard that client's gate.
        return int(
            self.client._lock.locked() or getattr(self.client, "outcome_pending", False)
        )

    @property
    def alive(self):
        # The client only spawns after its request gate has accepted a call.
        # A source-media request can end its process while retaining the slot.
        if self.client._lock.locked():
            return True
        if self.client._closed:
            return False
        process = self.process
        return (
            process is None
            or self.exit_code is not None
            or not self.client._has_exited(process)
        )

    @property
    def teardown_confirmed(self):
        # A stop concurrent with an in-progress launch must keep its slot.
        return not self.client._lock.locked() and _client_gone(self.client, 0)

    def start(self):
        pass  # ProviderWorkerClient starts on the first admitted request.

    def close(self, grace=5.0):
        if grace > 0:
            self.client.stop(grace_seconds=grace)
        else:
            self.client.cancel()
