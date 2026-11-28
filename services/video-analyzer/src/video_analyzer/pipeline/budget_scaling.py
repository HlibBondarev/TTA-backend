"""Duration-scaled per-job Gemini limits: static settings are floors for short clips."""

from __future__ import annotations

import math
from dataclasses import dataclass

from video_analyzer.config import Settings

SECONDS_PER_MINUTE: float = 60.0
# Absorbs float noise so e.g. 6.0 x (2420 / 60) = 242.00000000000003 rounds up to 242, not 243.
_CEIL_EPSILON: float = 1e-9


@dataclass(frozen=True, slots=True)
class ScaledJobLimits:
    """Per-job limits after scaling with the video duration (``None`` means unlimited)."""

    duration_minutes: float
    max_calls: int | None
    max_cost_usd: float | None
    verifier_max_candidates: int


def scale_job_limits(settings: Settings, duration_sec: float) -> ScaledJobLimits:
    """Scale the call, cost and verifier-candidate limits with the video duration.

    Each limit is ``max(static floor, per-minute rate x duration in minutes)``, so a short clip
    keeps the static defaults while a full match gets proportionally more headroom. An unlimited
    (``None``) static limit stays unlimited.

    Args:
        settings: Service settings holding the static floors and per-video-minute rates.
        duration_sec: Probed video duration in seconds (negative values count as zero).

    Returns:
        The scaled limits for one job.
    """
    minutes = max(0.0, duration_sec) / SECONDS_PER_MINUTE
    return ScaledJobLimits(
        duration_minutes=minutes,
        max_calls=_scaled_count(
            settings.gemini_max_calls_per_job, settings.gemini_max_calls_per_video_minute, minutes
        ),
        max_cost_usd=_scaled_cost(
            settings.gemini_max_estimated_cost_usd,
            settings.gemini_max_cost_usd_per_video_minute,
            minutes,
        ),
        verifier_max_candidates=_scaled_ceil(
            settings.verifier_max_candidates,
            settings.verifier_max_candidates_per_video_minute,
            minutes,
        ),
    )


def _scaled_ceil(floor: int, rate_per_minute: float, minutes: float) -> int:
    return max(floor, math.ceil(rate_per_minute * minutes - _CEIL_EPSILON))


def _scaled_count(floor: int | None, rate_per_minute: float, minutes: float) -> int | None:
    if floor is None:
        return None
    return _scaled_ceil(floor, rate_per_minute, minutes)


def _scaled_cost(floor: float | None, rate_per_minute: float, minutes: float) -> float | None:
    if floor is None:
        return None
    # Unrounded: rounding to cents first would erase sub-cent per-minute allowances.
    return max(floor, rate_per_minute * minutes)
