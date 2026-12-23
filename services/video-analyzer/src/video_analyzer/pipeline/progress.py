"""Progress of a job stage whose tasks finish on several threads."""

from __future__ import annotations

import threading
from collections.abc import Callable

ProgressCallback = Callable[[str, int], None]
"""Receives the stage of a job and its progress in percent."""


class ProgressTracker:
    """Thread-safe progress reporter; each completed task advances ``total`` by some units."""

    def __init__(
        self,
        callback: ProgressCallback | None,
        stage: str,
        total: int,
        base: int,
        span: int,
    ) -> None:
        self._callback = callback
        self._stage = stage
        self._total = max(1, total)
        self._base = base
        self._span = span
        self._done = 0
        self._lock = threading.Lock()

    def advance(self, stage: str | None = None, units: int = 1) -> None:
        """Record ``units`` of finished work, optionally reporting under a different ``stage``."""
        if self._callback is None:
            return
        # Percentage computation and delivery share one critical section so concurrent workers
        # can never emit updates out of order (e.g. 60 % arriving after 65 %).
        with self._lock:
            self._done += units
            pct = self._base + int((self._done / self._total) * self._span)
            self._callback(stage or self._stage, pct)
