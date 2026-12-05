"""Detector wrapper that counts inference calls (the billable unit of a remote detector)."""

from __future__ import annotations

import threading

import numpy as np

from video_analyzer.detectors.base import BaseObjectDetector, Detection


class CountingDetector(BaseObjectDetector):
    """Counts ``detect`` calls of the wrapped detector, safely across Phase A worker threads."""

    def __init__(self, inner: BaseObjectDetector) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self._calls = 0
        self.supports_concurrent_inference = inner.supports_concurrent_inference

    @property
    def call_count(self) -> int:
        """Number of ``detect`` calls started so far."""
        with self._lock:
            return self._calls

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        with self._lock:
            self._calls += 1
        return self._inner.detect(frame_bgr)

    def warmup(self) -> None:
        self._inner.warmup()

    def provider_info(self) -> dict[str, str]:
        return self._inner.provider_info()
