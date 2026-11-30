"""Verifier interface (facilitates testing and model swaps)."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path

from video_analyzer.pass1.models import (
    LabelConflictGroup,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.verifier.goal_backtrack import GoalBacktrackRequest, GoalBacktrackResponse
from video_analyzer.verifier.models import VerificationResult


class BaseEventVerifier(ABC):
    """Re-checks Pass 1 candidates on short clips before they reach Pass 2."""

    @property
    def max_candidates(self) -> int | None:
        """Configured candidate cap used when a job gives none (``None``: no own cap)."""
        return None

    @abstractmethod
    def verify(
        self,
        context: AnalysisContext,
        events: Sequence[Pass1EventCandidate],
        anchors: Sequence[Pass1AnchorCandidate],
        mezzanine_path: Path,
        work_dir: Path,
        conflict_groups: Sequence[LabelConflictGroup] = (),
        cancel_event: threading.Event | None = None,
        max_candidates: int | None = None,
        duration_sec: float | None = None,
    ) -> VerificationResult:
        """Verify ``events`` and ``anchors`` using clips cut from ``mezzanine_path``.

        Implementations must fail open: when verification is impossible (breaker, budget, API
        error) the candidate is kept and flagged for review instead of being lost.

        Args:
            max_candidates: Per-job override of the configured candidate cap (e.g. scaled with
                the video duration); ``None`` keeps the configured cap.
            duration_sec: Probed video duration; no anchor is re-timed past it.
        """

    def backtrack_goals(
        self,
        context: AnalysisContext,
        requests: Sequence[GoalBacktrackRequest],
        mezzanine_path: Path,
        work_dir: Path,
        cancel_event: threading.Event | None = None,
    ) -> GoalBacktrackResponse:
        """Ask, for every goal clip in ``requests``, which tracked-team action caused it (#182).

        Implementations must fail open: a clip without an answer changes nothing. The default
        asks nothing (verifiers without back-tracking support).
        """
        return GoalBacktrackResponse()
