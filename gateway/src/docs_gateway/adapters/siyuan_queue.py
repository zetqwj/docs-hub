"""Pure-stdlib async background queue for Track A -> Track B SiYuan mirroring."""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from docs_gateway.adapters.siyuan_sync import SiYuanSyncAdapter

KST = ZoneInfo("Asia/Seoul")
LOGGER = logging.getLogger(__name__)


def disabled_queue_stats() -> dict[str, Any]:
    """Return consistent telemetry payload when SiYuan mirroring is disabled."""
    return {
        "enabled": False, "running": False, "queue_depth": 0, "pending_count": 0,
        "in_flight": None, "processed_count": 0, "failed_count": 0,
        "retry_count": 0, "retrying_paths": [], "last_error": None,
    }


class SiYuanMirrorQueue:
    """Single-worker deduplicated FIFO queue with fail-visible retry & telemetry."""

    def __init__(
        self,
        adapter: SiYuanSyncAdapter,
        *,
        max_attempts: int = 3,
        base_backoff_seconds: float = 1.0,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if base_backoff_seconds < 0:
            raise ValueError("base_backoff_seconds must be >= 0")
        self.adapter = adapter
        self.max_attempts = max_attempts
        self.base_backoff_seconds = float(base_backoff_seconds)
        self._cond = threading.Condition(threading.Lock())
        self._pending: OrderedDict[str, bool] = OrderedDict()
        self._in_flight: str | None = None
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._processed_count = 0
        self._failed_count = 0
        self._retry_count = 0
        self._retrying_paths: dict[str, int] = {}
        self._last_error: dict[str, Any] | None = None

    def _ensure_started_locked(self) -> None:
        if self._stopping:
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="siyuan-mirror-queue",
                daemon=True,
            )
            self._thread.start()

    def start(self) -> None:
        """Start the daemon worker thread idempotently."""
        with self._cond:
            self._ensure_started_locked()

    def enqueue(self, rel_path: str, *, refresh_indexes: bool = False) -> bool:
        """Coalesce and enqueue `rel_path` for background Track B mirroring."""
        norm = rel_path.strip().lstrip("/")
        if not norm:
            return False
        with self._cond:
            if self._stopping:
                return False
            prev = self._pending.get(norm, False)
            self._pending[norm] = prev or refresh_indexes
            self._ensure_started_locked()
            self._cond.notify_all()
            return True

    def flush(self, timeout: float = 10.0) -> bool:
        """Block until pending and in-flight mirror items drain or timeout expires."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._pending or self._in_flight is not None:
                if self._stopping and self._in_flight is None:
                    return not self._pending
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def stop(self, timeout: float = 5.0) -> None:
        """Signal graceful stop and join the worker thread within `timeout`."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def stats(self) -> dict[str, Any]:
        """Return thread-safe telemetry snapshot for `/healthz`."""
        with self._cond:
            return {
                "enabled": True,
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "queue_depth": len(self._pending) + (1 if self._in_flight is not None else 0),
                "pending_count": len(self._pending),
                "in_flight": self._in_flight,
                "processed_count": self._processed_count,
                "failed_count": self._failed_count,
                "retry_count": self._retry_count,
                "retrying_paths": sorted(self._retrying_paths.keys()),
                "last_error": dict(self._last_error) if self._last_error is not None else None,
            }

    def _wait_backoff(self, delay_seconds: float) -> bool:
        """Wait `delay_seconds` unless stopping; returns True if stop was signaled."""
        if delay_seconds <= 0:
            return self._stopping
        deadline = time.monotonic() + delay_seconds
        while not self._stopping:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._cond.wait(timeout=remaining)
        return True

    def _process_one(self, rel_path: str, refresh_indexes: bool) -> None:
        for attempt in range(1, self.max_attempts + 1):
            try:
                is_new = not self.adapter.has_synced_state(rel_path)
                self.adapter.sync_track_a_to_siyuan(
                    rel_path,
                    refresh_indexes=refresh_indexes or is_new,
                )
                with self._cond:
                    self._processed_count += 1
                    self._retrying_paths.pop(rel_path, None)
                return
            except Exception as exc:
                err_info = {
                    "rel_path": rel_path,
                    "error": str(exc),
                    "attempt": attempt,
                    "max_attempts": self.max_attempts,
                    "at": datetime.now(KST).isoformat(),
                }
                if attempt < self.max_attempts:
                    delay = self.base_backoff_seconds * (2 ** (attempt - 1))
                    LOGGER.warning("SiYuan mirror failed for %s (%d/%d): %s; retrying in %.2fs", rel_path, attempt, self.max_attempts, exc, delay)
                    with self._cond:
                        self._last_error = err_info
                        self._retry_count += 1
                        self._retrying_paths[rel_path] = attempt
                        if self._wait_backoff(delay):
                            self._retrying_paths.pop(rel_path, None)
                            return
                else:
                    LOGGER.error("SiYuan mirror exhausted retries for %s (%d/%d): %s", rel_path, attempt, self.max_attempts, exc)
                    with self._cond:
                        self._last_error = err_info
                        self._failed_count += 1
                        self._retrying_paths.pop(rel_path, None)

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._stopping:
                    self._cond.wait()
                if self._stopping:
                    return
                rel_path, refresh_indexes = self._pending.popitem(last=False)
                self._in_flight = rel_path
            try:
                self._process_one(rel_path, refresh_indexes)
            finally:
                with self._cond:
                    self._in_flight = None
                    self._cond.notify_all()
