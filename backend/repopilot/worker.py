from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from typing import Any

from .db import Database, LeaseLostError


class BackgroundWorker:
    """A single durable SQLite-backed worker with renewable leases."""

    def __init__(
        self,
        db: Database,
        callbacks: Callable[[dict[str, Any]], None] | dict[str, Callable[[dict[str, Any]], None]],
        *,
        lease_seconds: float = 120.0,
        poll_interval: float = 0.2,
        worker_id: str | None = None,
    ) -> None:
        self.db = db
        self.callbacks = callbacks
        self.lease_seconds = lease_seconds
        self.poll_interval = poll_interval
        self.worker_id = worker_id or f"worker-{uuid.uuid4()}"
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.db.recover_expired_jobs()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=self.worker_id, daemon=True)
        self._thread.start()

    def stop(self, *, drain: bool = False) -> None:
        """Stop polling; optionally wait for the currently claimed job to finish."""
        self._stop.set()
        self._wake.set()
        if self._thread:
            timeout = None if drain else max(2.0, self.poll_interval * 4)
            self._thread.join(timeout=timeout)

    def wake(self) -> None:
        self._wake.set()

    def _process(self, job: dict[str, Any]) -> None:
        if callable(self.callbacks):
            self.callbacks(job)
            return
        callback = self.callbacks.get(job["action"])
        if not callback:
            raise RuntimeError(f"no callback registered for job action {job['action']}")
        callback(job)

    def run_once(self) -> bool:
        job = self.db.claim_job(self.worker_id, self.lease_seconds)
        if not job:
            return False
        heartbeat_stop = threading.Event()
        lease_lost = threading.Event()
        lease_token = str(job["lease_token"])

        def heartbeat() -> None:
            interval = max(0.05, self.lease_seconds / 3)
            while not heartbeat_stop.wait(interval):
                if not self.db.heartbeat_job(int(job["id"]), self.worker_id, lease_token, self.lease_seconds):
                    lease_lost.set()
                    return

        heartbeat_thread = threading.Thread(target=heartbeat, name=f"{self.worker_id}-heartbeat", daemon=True)
        heartbeat_thread.start()
        try:
            self._process(job)
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1)
            if lease_lost.is_set():
                return True
            self.db.complete_job(int(job["id"]), self.worker_id, lease_token)
        except LeaseLostError:
            # A replacement owner is responsible for recovery. The stale
            # worker must not mutate the replacement claim or mark it failed.
            pass
        except Exception as exc:
            self.db.fail_job(int(job["id"]), self.worker_id, lease_token, str(exc))
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1)
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self.run_once():
                continue
            self._wake.wait(self.poll_interval)
            self._wake.clear()
