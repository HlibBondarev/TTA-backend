"""Pipeline stage wiring the match orientation into the orchestrator.

``resolve`` runs after anchor reconciliation and before verification; once the anchors are
verified, ``event_verifier_sides`` places the events so the event verifier prompt can state the
resolved side of each event's period; ``finalize`` runs after the chronological period
segmentation and applies the deterministic polarity repair (or flags side-dependent events when
unresolved).
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient, VideoChunk
from video_analyzer.pass1.models import (
    Pass1AnchorCandidate,
    Pass1ChunkResult,
    Pass1EventCandidate,
)
from video_analyzer.pass1.period_segmenter import PeriodRules
from video_analyzer.pipeline.orientation import (
    ORIENTATION_UNRESOLVED,
    MatchOrientation,
    PeriodSideObservation,
    PeriodTimeline,
    annotate_events,
    pass1_observations,
    resolve_match_orientation,
)
from video_analyzer.pipeline.polarity_repair import (
    PolarityRepairer,
    PolarityRepairResult,
    flag_side_dependent_events,
)
from video_analyzer.pipeline.sprint_lineup import SprintLineupDetector, mezzanine_frame_grabber
from video_analyzer.pipeline.verifier_sides import VerifierSides
from video_analyzer.schemas.draft import OrientationDiagnostics, OrientationRepairDiagnostics
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import SportProfile

_IMPLAUSIBLE_TIMELINE_WARNING = (
    "Provisional PeriodStart anchors are closer than a nominal period or out of order; the "
    "verifier gets no resolved side and sprint line-ups are not read (the runtime hint, if any, "
    "still applies after segmentation)."
)


@dataclass(slots=True)
class OrientationResolution:
    """The resolved orientation and the timeline used before the final segmentation.

    ``timeline`` is ``None`` when the provisional period starts are implausible: verification
    may still drop a false start and renumber later periods, so no side is derived from them.
    """

    orientation: MatchOrientation
    timeline: PeriodTimeline | None
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class OrientationFinalization:
    """Events after the polarity repair plus the draft diagnostics."""

    events: list[Pass1EventCandidate]
    diagnostics: OrientationDiagnostics | None
    warnings: list[str] = field(default_factory=list)


class OrientationStage:
    """Resolves the match orientation and applies it to the event candidates."""

    def __init__(
        self, ffmpeg_client: FFmpegClient, detector: SprintLineupDetector | None = None
    ) -> None:
        self._ffmpeg = ffmpeg_client
        self._detector = detector or SprintLineupDetector()

    def resolve(
        self,
        analysis: AnalysisContext,
        chunk_results: Sequence[tuple[VideoChunk, Pass1ChunkResult]],
        anchors: Sequence[Pass1AnchorCandidate],
        mezzanine_path: Path,
        rules: PeriodRules,
        cancel_event: threading.Event | None = None,
    ) -> OrientationResolution:
        """Resolve the orientation: runtime hint, then sprint line-ups, then a Pass 1 tie-break."""
        profile = analysis.profile
        swap = profile.ends_swap_after_period
        hint = analysis.hints.period1_defended_side
        timeline = PeriodTimeline.from_anchors(anchors, profile.period_start_lead_sec)
        if not timeline.is_plausible(rules.nominal_period_sec):
            orientation = resolve_match_orientation(ends_swap_after_period=swap, hint=hint)
            return OrientationResolution(orientation, None, [_IMPLAUSIBLE_TIMELINE_WARNING])
        if not profile.goal_side_rules or hint is not None:
            orientation = resolve_match_orientation(ends_swap_after_period=swap, hint=hint)
            return OrientationResolution(orientation, timeline)
        lineup, warnings = self._observe_lineups(analysis, timeline, mezzanine_path, cancel_event)
        pass1 = pass1_observations(
            ((chunk.start_sec, result.tracked_attack_direction) for chunk, result in chunk_results),
            timeline,
        )
        orientation = resolve_match_orientation(
            ends_swap_after_period=swap, lineup=lineup, pass1=pass1
        )
        return OrientationResolution(orientation, timeline, warnings)

    def _observe_lineups(
        self,
        analysis: AnalysisContext,
        timeline: PeriodTimeline,
        mezzanine_path: Path,
        cancel_event: threading.Event | None,
    ) -> tuple[list[PeriodSideObservation], list[str]]:
        if not timeline.starts:
            return [], ["Sprint line-up detection skipped: no PeriodStart anchor."]
        if not mezzanine_path.is_file():
            return [], ["Sprint line-up detection skipped: the local mezzanine is missing."]
        try:
            grabber = mezzanine_frame_grabber(
                self._ffmpeg, mezzanine_path, cancel_event=cancel_event
            )
        except FFmpegCancelledError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            return [], [f"Sprint line-up detection skipped: cannot probe the mezzanine: {exc}"]
        return self._detector.observe(
            timeline.starts,
            grabber,
            analysis.hints.tracked_cap_color_hint,
            analysis.hints.opponent_cap_color_hint,
        )

    @staticmethod
    def event_verifier_sides(
        resolution: OrientationResolution,
        verified_anchors: Sequence[Pass1AnchorCandidate],
        events: Sequence[Pass1EventCandidate],
        rules: PeriodRules,
        duration_sec: float,
    ) -> VerifierSides | None:
        """Sides the event verifier may be told, or ``None`` while the orientation is unresolved.

        Runs after anchor verification, so the periods come from the verified anchors and no
        later verification outcome can drop or re-time a ``PeriodStart``.
        """
        if not resolution.orientation.is_resolved:
            return None
        return VerifierSides.after_anchor_verification(
            verified_anchors, events, rules, duration_sec
        )

    @staticmethod
    def finalize(
        analysis: AnalysisContext,
        events: Sequence[Pass1EventCandidate],
        orientation: MatchOrientation,
    ) -> OrientationFinalization:
        """Apply the orientation to segmented, live events (dead time is already filtered)."""
        return apply_orientation(
            events,
            orientation,
            analysis.profile,
            analysis.event_catalog,
            periods_count=analysis.snapshot.sport_configuration.periods_count,
            tracked_cap_color_hint=analysis.hints.tracked_cap_color_hint,
        )


def apply_orientation(
    events: Sequence[Pass1EventCandidate],
    orientation: MatchOrientation,
    profile: SportProfile,
    catalog: Sequence[EventDefinition],
    *,
    periods_count: int,
    tracked_cap_color_hint: str | None = None,
) -> OrientationFinalization:
    """Annotate segmented events, then repair them (resolved) or flag them (unresolved).

    Shared by the pipeline and the offline replay, so both apply exactly the same rules.
    """
    annotate_events(events, orientation)
    if not profile.goal_side_rules:
        return OrientationFinalization(list(events), None)
    if not orientation.is_resolved:
        flagged = flag_side_dependent_events(events, profile)
        warning = (
            f"{ORIENTATION_UNRESOLVED}: the match orientation could not be resolved; "
            f"{flagged} side-dependent event(s) flagged for review."
        )
        diagnostics = _diagnostics(orientation, periods_count, PolarityRepairResult([]), flagged)
        return OrientationFinalization(list(events), diagnostics, [warning])
    result = PolarityRepairer(profile, catalog, tracked_cap_color_hint).repair(events, orientation)
    diagnostics = _diagnostics(orientation, periods_count, result, 0)
    return OrientationFinalization(result.events, diagnostics, list(result.warnings))


def _diagnostics(
    orientation: MatchOrientation,
    periods_count: int,
    result: PolarityRepairResult,
    flagged: int,
) -> OrientationDiagnostics:
    periods = range(1, periods_count + 1)
    sides = {str(n): side for n in periods if (side := orientation.defended_side(n)) is not None}
    return OrientationDiagnostics(
        period1_defended_side=orientation.period1_defended_side,
        ends_swap_after_period=orientation.ends_swap_after_period,
        source=orientation.source.value,
        confidence=round(orientation.confidence, 4),
        defended_side_by_period=sides,
        repairs=[OrientationRepairDiagnostics(**repair.to_dict()) for repair in result.repairs],
        flagged_unresolved_event_count=flagged,
    )
