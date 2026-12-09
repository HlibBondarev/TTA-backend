"""One bounded cap-OCR retry after an ``OCR_CAP_COLOR_MISMATCH`` (#208).

The cap color guard runs after the actor pick: when the OCR reading shows a wrong cap color,
the pick was not the actor. Before #208 the guard only cleared the lineup id. Now the runner-up
eligible tracked tracklet of the same window gets its own crops and **one** more OCR call.

The bound is structural: Phase A prepares at most one runner-up crop bundle per event, and
Phase B consumes it at most once (the bundle is released afterwards), so no event can make more
than ``MAX_CAP_COLOR_RETRIES_PER_EVENT`` extra OCR calls.

A retry never auto-confirms: the event already showed one wrong pick, so an accepted retry
reading only ranks the lineup candidates for review (``OCR_CAP_COLOR_RETRY``).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from video_analyzer.pass2.actor_matcher import ActorMatchResult
from video_analyzer.pass2.assist_scorer_guard import (
    FALLBACK_TEAM_CLASSES,
    RankedActor,
    ranked_actors,
)
from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.schemas.draft import GeminiTokenUsage

MAX_CAP_COLOR_RETRIES_PER_EVENT: int = 1
"""Extra cap OCR calls an event may make after its reading failed the cap color guard."""

REVIEW_OCR_CAP_COLOR_RETRY = "OCR_CAP_COLOR_RETRY"
"""Review reason: the lineup candidates come from the runner-up after a cap color mismatch."""

_SCORE_DIGITS = 4


class CapColorRetryStatus(StrEnum):
    """Outcome of the single retry."""

    ACCEPTED = "ACCEPTED"
    """The runner-up's reading passed the cap color guard."""
    REJECTED = "REJECTED"
    """The runner-up's reading also showed a wrong cap color."""
    FAILED = "FAILED"
    """The resolver call failed; the first reading's outcome is kept."""


@dataclass(frozen=True, slots=True)
class CapColorRetry:
    """The retry of one event, for the lineup, the counters and the debug JSON."""

    actor: RankedActor
    status: CapColorRetryStatus
    cap_result: CapResolutionResult | None = None
    error: str | None = None
    token_usage: GeminiTokenUsage | None = None
    """Usage of the retry call, counted in the job's Gemini usage like the first reading."""

    @property
    def accepted(self) -> bool:
        return self.status is CapColorRetryStatus.ACCEPTED

    def to_debug_dict(self) -> dict[str, object]:
        """Return a JSON-serializable record of the retry."""
        cap = self.cap_result
        return {
            "trackId": self.actor.track_id,
            "matchScore": round(self.actor.score, _SCORE_DIGITS),
            "teamClass": str(self.actor.team_class),
            "status": str(self.status),
            "resolvedCapNumber": cap.resolved_cap_number if cap else None,
            "confidence": cap.confidence if cap else None,
            "observedCapColor": cap.observed_cap_color if cap else None,
            "tileCapColors": list(cap.tile_cap_colors) if cap else [],
            "error": self.error,
        }


def runner_up_actor(result: ActorMatchResult | None) -> RankedActor | None:
    """The best-ranked eligible tracked tracklet other than the pick, or ``None``.

    Ranks with the scores that chose the pick (:func:`ranked_actors`: the refined ranking when
    it replaced the single-frame pick). Opponent, unknown and excluded tracklets are never
    retried; equal scores go to the lower track id.
    """
    if result is None or result.matched is None:
        return None
    pick = result.matched.tracklet.track_id
    eligible = [
        actor
        for actor in ranked_actors(result)
        if actor.track_id != pick and actor.team_class in FALLBACK_TEAM_CLASSES and actor.score > 0
    ]
    return min(eligible, key=lambda actor: (-actor.score, actor.track_id), default=None)


def retry_counts(retries: Iterable[CapColorRetry]) -> dict[str, int]:
    """Count retries per status (zero counts included), for the job diagnostics."""
    counts = {str(status): 0 for status in CapColorRetryStatus}
    for retry in retries:
        counts[str(retry.status)] += 1
    return counts
