"""Multi-frame actor matching with event-time refinement and ball-carrier evidence (#183).

The single-frame :class:`~video_analyzer.pass2.actor_matcher.ActorMatcher` stays the default.
This module adds a refined re-ranking that runs only when
``Settings.pass2_refined_actor_matching`` is on.

**Scoring (phase 2).** A tracklet is scored on two evidence channels: the spatial match against
the Pass 1 box and the ball-carrier evidence (possession before the release, trajectory origin).
Their weights are renormalised over the channels that exist: without a Pass 1 box there is no
spatial channel, and when no tracklet holds the ball there is no carrier channel. The team bonus
then only adds to a tracklet's own evidence and scales with it, so a tracklet without spatial and
without carrier evidence scores exactly 0. When no channel exists at all, every score is 0, the
refinement makes no pick, and the single-frame result stands. A low spatial score never excludes
a ball carrier: it is only a lower term.

**Thresholds.** They were validated on the OCR-free actor-track labels of Rerun #1 (#206):
the result is flat across the weights, the carrier window and ``MIN_REFINED_SCORE``. The one
threshold added in phase 2, :data:`MAX_BALL_SPEED`, is a physical bound, not a fitted value.

The functions here are pure and work on :class:`FrameEvidence`, which can be built either from a
live :class:`~video_analyzer.pass2.tracker.TrackingResult` or from the ``frameEvidence`` block of
an ``event_NNN_pass2.json`` record. The live pipeline and the offline replay therefore share one
implementation.

Schema versions of the persisted block:

* **1** (#183): the Pass 1 hint, per-frame tracklet boxes and the kept ball of every frame.
* **2** (#204): ``ball`` is replaced by ``ballCandidates``, every ball candidate with its
  ``rejectReason`` (``null`` for a kept ball), plus the per-frame camera ``frameWarps``, the
  ``excludedPlayers`` and the ``waterMask`` source. Later ball filtering can therefore be
  replayed offline. Version 1 blocks are still read; their scene evidence is unknown.

  #205 adds optional keys to version 2 blocks: the event's role window ``pass2Window``, the
  time anchoring result (``pass1TimeSec``, ``anchoredTimeSec``, ``timeSource``) and, per track,
  the full-window vote shares (``opponentShare``) and ``diagnostics`` such as
  ``TEAM_VOTE_MIXED``. Blocks without them are still read; their window is then unknown.

Event-time refinement searches the event's role window (#205): ``[t - 4.0 s, t + 1.5 s]`` for
shot-class events and goals, the symmetric job window otherwise. The same search runs before
actor matching as the time anchoring stage (:mod:`~video_analyzer.pass2.time_anchoring`),
independently of the re-ranking switch.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from math import hypot
from typing import Any

from video_analyzer.detectors.base import CanonicalRole
from video_analyzer.pass2.auto_confirm_gates import runner_up_margin
from video_analyzer.pass2.scene_filter import Affine, FrameWarp, RejectReason
from video_analyzer.pass2.team_classifier import TeamClass, TeamEvidence
from video_analyzer.pass2.tracker import (
    BBox,
    FrameDetection,
    TrackingResult,
    Tracklet,
    _bbox_center,
    _bbox_iou,
)
from video_analyzer.sport.profile import Pass2Window

FRAME_EVIDENCE_SCHEMA_VERSION: int = 2
"""Version of the written ``frameEvidence`` block; bump it on any incompatible change."""
LEGACY_FRAME_EVIDENCE_SCHEMA_VERSION: int = 1
"""Pre-#204 version: kept balls only, no scene evidence. Still readable."""
SUPPORTED_FRAME_EVIDENCE_SCHEMA_VERSIONS: frozenset[int] = frozenset(
    {LEGACY_FRAME_EVIDENCE_SCHEMA_VERSION, FRAME_EVIDENCE_SCHEMA_VERSION}
)

# --- Event-time refinement -----------------------------------------------------------------
DEFAULT_SEARCH_HALF_WINDOW_SEC: float = 2.5
"""Search half-window of a block without a role window: the default Pass 2 window."""
DEFAULT_SEARCH_WINDOW: Pass2Window = Pass2Window.symmetric(DEFAULT_SEARCH_HALF_WINDOW_SEC)
MIN_REFINE_BALL_SAMPLES: int = 3
"""Ball samples needed inside the search window before the time is refined."""
MAX_BALL_SAMPLE_GAP_SEC: float = 0.75
"""Consecutive ball samples further apart than this are not linked into a motion segment."""
MIN_RELEASE_SPEED: float = 0.25
"""Ball speed, in frame diagonals per second, that counts as a release / motion onset."""
MAX_BALL_SPEED: float = 1.0
"""Fastest speed, in frame diagonals per second, two consecutive ball samples may imply.

A faster pair is taken for a detection that jumped to another ball-like object (a spare ball, a
float, a reflection), not for the ball in flight, and the link is cut like a sampling gap. On
Rerun #1 only 4.6% of the ball segments reach this speed; most are single-sample spikes or
out-and-back jumps. The bound is conservative: a real shot faster than it is treated like a
sampling gap, so that event keeps the Pass 1 time instead of an anchored release."""

# --- Multi-frame aggregation and ball-carrier evidence --------------------------------------
AGGREGATE_BEFORE_SEC: float = 1.0
AGGREGATE_AFTER_SEC: float = 0.5
CARRIER_BEFORE_SEC: float = 1.0
"""Possession is counted on ball frames in ``[t_ref - 1.0 s, t_ref]``."""
CARRIER_RADIUS_BOX_HEIGHTS: float = 1.0
"""Ball-to-player distance, in player box heights, within which a player may hold the ball."""
POSSESSION_WEIGHT: float = 0.7
ORIGIN_WEIGHT: float = 0.3
SHOT_SPATIAL_WEIGHT: float = 0.35
SHOT_CARRIER_WEIGHT: float = 0.50
"""Ball-carrier evidence outweighs box proximity for shot-class events."""
DEFAULT_SPATIAL_WEIGHT: float = 0.60
DEFAULT_CARRIER_WEIGHT: float = 0.25
IOU_WEIGHT: float = 0.55
PROXIMITY_WEIGHT: float = 0.35
PROXIMITY_DISTANCE_GAIN: float = 4.0
TRACKED_TEAM_BONUS: float = 0.15
TEAM_BONUS_FULL_EVIDENCE: float = 0.15
"""Evidence at which the team bonus is credited in full; below it the bonus scales down.

The bonus only separates teammates who are comparable on the real evidence. A track with no
spatial and no carrier evidence earns none, so team membership alone can never win."""
MIN_REFINED_SCORE: float = 0.15
"""A refined pick scoring below this keeps the single-frame result."""
DECISIVE_CARRIER_SCORE: float = 0.6
DECISIVE_CARRIER_MARGIN: float = 0.3
SCORE_DIGITS: int = 4

TIME_SOURCE_PASS1 = "PASS1"
TIME_SOURCE_BALL_RELEASE = "BALL_RELEASE"

_KEY_FRAME_INDEX = "frameIndex"
_KEY_TIME = "videoTimeSec"
_KEY_BBOX = "bbox"
_KEY_CONFIDENCE = "confidence"
_KEY_TRACK_ID = "trackId"
_KEY_TEAM_CLASS = "teamClass"
_KEY_REJECT_REASON = "rejectReason"
_KEY_PASS2_WINDOW = "pass2Window"
_KEY_PASS1_TIME = "pass1TimeSec"
_KEY_ANCHORED_TIME = "anchoredTimeSec"
_KEY_TIME_SOURCE = "timeSource"
_KEY_ACTOR_TIME = "actorTimeSec"
_KEY_WARP = "warp"
_AFFINE_VALUES = 6
COVERAGE_DIGITS = 4


@dataclass(frozen=True, slots=True)
class BoxSample:
    """One box of a tracklet or of the ball on one sampled frame."""

    frame_index: int
    video_time_sec: float
    bbox: BBox
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            _KEY_FRAME_INDEX: self.frame_index,
            # Full precision: replay must reproduce the live speed and tie-break decisions.
            _KEY_TIME: float(self.video_time_sec),
            _KEY_BBOX: [float(value) for value in self.bbox],
            _KEY_CONFIDENCE: float(self.confidence),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> BoxSample:
        bbox = tuple(float(value) for value in payload[_KEY_BBOX])
        if len(bbox) != 4:
            raise ValueError(f"'{_KEY_BBOX}' must have 4 values, got {len(bbox)}.")
        return cls(
            frame_index=int(payload[_KEY_FRAME_INDEX]),
            video_time_sec=float(payload[_KEY_TIME]),
            bbox=(bbox[0], bbox[1], bbox[2], bbox[3]),
            confidence=float(payload[_KEY_CONFIDENCE]),
        )


@dataclass(frozen=True, slots=True)
class TrackEvidence:
    """Per-frame boxes of one tracklet plus its team classification."""

    track_id: int
    samples: tuple[BoxSample, ...]
    team_class: TeamClass = TeamClass.UNKNOWN
    tracked_share: float = 0.0
    goalkeeper_evidence: bool = False
    opponent_share: float = 0.0
    """Full-window opponent vote share (#205); 0 in blocks written before #205."""
    diagnostics: tuple[str, ...] = ()
    """Team-vote diagnostics such as ``TEAM_VOTE_MIXED`` (#205); debug only."""

    def to_dict(self) -> dict[str, Any]:
        return {
            _KEY_TRACK_ID: self.track_id,
            _KEY_TEAM_CLASS: str(self.team_class),
            "trackedShare": float(self.tracked_share),
            "opponentShare": float(self.opponent_share),
            "goalkeeperEvidence": self.goalkeeper_evidence,
            "diagnostics": list(self.diagnostics),
            "observations": [sample.to_dict() for sample in self.samples],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> TrackEvidence:
        return cls(
            track_id=int(payload[_KEY_TRACK_ID]),
            samples=tuple(BoxSample.from_dict(item) for item in payload.get("observations", [])),
            team_class=TeamClass(str(payload.get(_KEY_TEAM_CLASS) or TeamClass.UNKNOWN)),
            tracked_share=float(payload.get("trackedShare") or 0.0),
            goalkeeper_evidence=bool(payload.get("goalkeeperEvidence")),
            opponent_share=float(payload.get("opponentShare") or 0.0),
            diagnostics=tuple(str(item) for item in payload.get("diagnostics") or ()),
        )


@dataclass(frozen=True, slots=True)
class CandidateSample:
    """A ball candidate or player detection and why it was rejected (``None``: kept)."""

    sample: BoxSample
    reject_reason: RejectReason | None = None

    def to_dict(self) -> dict[str, Any]:
        reason = None if self.reject_reason is None else str(self.reject_reason)
        return {**self.sample.to_dict(), _KEY_REJECT_REASON: reason}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CandidateSample:
        if not isinstance(payload, Mapping):
            raise ValueError(f"candidate must be an object, got {type(payload).__name__}.")
        reason = payload.get(_KEY_REJECT_REASON)
        return cls(
            sample=BoxSample.from_dict(payload),
            reject_reason=None if reason is None else RejectReason(str(reason)),
        )


@dataclass(frozen=True, slots=True)
class SceneEvidence:
    """Everything the #204 scene filter saw and decided in one window (schema v2).

    Attributes:
        ball_candidates: Every ball candidate of every frame with its reject reason.
        frame_warps: Camera-motion warp of every frame, so world-static tests can be replayed.
        excluded_players: Player detections dropped before tracking, with their reasons.
        water_mask_source: ``FRAMES`` or ``POOL_ROI``; ``None`` when no usable mask existed.
        water_coverage: Water share of the frame for that mask.
    """

    ball_candidates: tuple[CandidateSample, ...] = ()
    frame_warps: tuple[FrameWarp, ...] = ()
    excluded_players: tuple[CandidateSample, ...] = ()
    water_mask_source: str | None = None
    water_coverage: float | None = None

    @property
    def kept_balls(self) -> tuple[BoxSample, ...]:
        return tuple(c.sample for c in self.ball_candidates if c.reject_reason is None)

    def to_dict(self) -> dict[str, Any]:
        water = None
        if self.water_mask_source is not None:
            water = {"source": self.water_mask_source, "coverage": self.water_coverage}
        return {
            "ballCandidates": [candidate.to_dict() for candidate in self.ball_candidates],
            "frameWarps": [_warp_to_dict(frame_warp) for frame_warp in self.frame_warps],
            "excludedPlayers": [player.to_dict() for player in self.excluded_players],
            "waterMask": water,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SceneEvidence:
        water = payload.get("waterMask")
        water = water if isinstance(water, Mapping) else {}
        coverage = water.get("coverage")
        return cls(
            ball_candidates=_candidates(payload.get("ballCandidates")),
            frame_warps=tuple(_warp_from_dict(item) for item in payload.get("frameWarps") or []),
            excluded_players=_candidates(payload.get("excludedPlayers")),
            water_mask_source=None if water.get("source") is None else str(water["source"]),
            water_coverage=None if coverage is None else float(coverage),
        )


def _candidates(items: Any) -> tuple[CandidateSample, ...]:
    return tuple(CandidateSample.from_dict(item) for item in items or [])


def _warp_to_dict(frame_warp: FrameWarp) -> dict[str, Any]:
    warp = None if frame_warp.warp is None else [float(value) for value in frame_warp.warp]
    return {
        _KEY_FRAME_INDEX: frame_warp.frame_index,
        _KEY_TIME: float(frame_warp.video_time_sec),
        _KEY_WARP: warp,
    }


def _warp_from_dict(payload: Mapping[str, Any]) -> FrameWarp:
    return FrameWarp(
        frame_index=int(payload[_KEY_FRAME_INDEX]),
        video_time_sec=float(payload[_KEY_TIME]),
        warp=_affine_or_none(payload.get(_KEY_WARP)),
    )


def _affine_or_none(value: Any) -> Affine | None:
    if value is None:
        return None
    flat = [float(item) for item in value]
    if len(flat) != _AFFINE_VALUES:
        raise ValueError(f"'{_KEY_WARP}' must have {_AFFINE_VALUES} values, got {len(flat)}.")
    return flat[0], flat[1], flat[2], flat[3], flat[4], flat[5]


@dataclass(frozen=True, slots=True)
class EventHint:
    """What Pass 1 said about the event, persisted so a replay is self-contained."""

    event_time_sec: float
    pass1_confidence: float
    target_bbox_normalized: tuple[float, float, float, float] | None
    is_shot: bool
    """The player shoots: an ``isShot`` definition or a shot action of the profile such as ``Shot
    Blocked`` (#265), but never a ``Save``, whose goalkeeper only stops the ball (#285)."""
    is_ball_action: bool
    is_goalkeeper_event: bool
    window: Pass2Window | None = None
    """Role window of the event (#205); ``None`` in blocks written before #205."""
    actor_time_sec: float | None = None
    """Time ``target_bbox_normalized`` was localized at (#213); ``None``: the refined time."""

    @property
    def refines_time(self) -> bool:
        """Event-time refinement applies to shot-class and possession events only."""
        return self.is_shot or self.is_ball_action

    @property
    def search_window(self) -> Pass2Window:
        """Span searched for the ball release: the role window, else the default window."""
        return self.window or DEFAULT_SEARCH_WINDOW


@dataclass(frozen=True, slots=True)
class FrameEvidence:
    """Per-frame tracklet and ball boxes of one Pass 2 window.

    Attributes:
        ball: The kept ball boxes, the only ones refinement uses.
        scene: Scene-filter evidence; ``None`` for a version 1 block.
    """

    hint: EventHint
    frame_width: int
    frame_height: int
    tracks: tuple[TrackEvidence, ...] = ()
    ball: tuple[BoxSample, ...] = ()
    scene: SceneEvidence | None = None
    anchor: TimeRefinement | None = None
    """Time the live matcher used (#205); ``None``: the Pass 1 time, as before #205."""

    @property
    def diagonal(self) -> float:
        return max(1.0, hypot(self.frame_width, self.frame_height))

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable ``frameEvidence`` block (always the current schema).

        Without scene evidence the kept balls are written as unrejected candidates.
        """
        hint = self.hint
        scene = self.scene or SceneEvidence(
            ball_candidates=tuple(CandidateSample(sample) for sample in self.ball)
        )
        return {
            "schemaVersion": FRAME_EVIDENCE_SCHEMA_VERSION,
            "eventTimeSec": hint.event_time_sec,
            _KEY_PASS2_WINDOW: hint.window.to_dict() if hint.window is not None else None,
            **self._anchor_dict(),
            "pass1Confidence": hint.pass1_confidence,
            "targetBboxNormalized": (
                list(hint.target_bbox_normalized) if hint.target_bbox_normalized else None
            ),
            "isShot": hint.is_shot,
            "isBallAction": hint.is_ball_action,
            "isGoalkeeperEvent": hint.is_goalkeeper_event,
            **self._actor_time_dict(),
            "frameWidth": self.frame_width,
            "frameHeight": self.frame_height,
            "tracks": [track.to_dict() for track in self.tracks],
            **scene.to_dict(),
        }

    def _actor_time_dict(self) -> dict[str, Any]:
        """The actor box time key (#213); empty when the box applies at the refined time."""
        if self.hint.actor_time_sec is None:
            return {}
        return {_KEY_ACTOR_TIME: self.hint.actor_time_sec}

    def _anchor_dict(self) -> dict[str, Any]:
        """The time anchoring keys (#205); empty when the matcher was given no anchor."""
        if self.anchor is None:
            return {}
        return {
            _KEY_PASS1_TIME: self.anchor.pass1_time_sec,
            _KEY_ANCHORED_TIME: self.anchor.refined_time_sec,
            _KEY_TIME_SOURCE: self.anchor.source,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> FrameEvidence:
        """Parse a persisted ``frameEvidence`` block of schema version 1 or 2.

        Raises:
            ValueError: On an unknown schema version or a malformed block.
        """
        version = payload.get("schemaVersion")
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version not in SUPPORTED_FRAME_EVIDENCE_SCHEMA_VERSIONS
        ):
            raise ValueError(f"unsupported frameEvidence schemaVersion: {version!r}")
        try:
            scene = None
            if version == LEGACY_FRAME_EVIDENCE_SCHEMA_VERSION:
                ball = tuple(BoxSample.from_dict(item) for item in payload.get("ball", []))
            else:
                scene = SceneEvidence.from_dict(payload)
                ball = scene.kept_balls
            hint = _hint_from_dict(payload)
            return cls(
                hint=hint,
                frame_width=int(payload["frameWidth"]),
                frame_height=int(payload["frameHeight"]),
                tracks=tuple(TrackEvidence.from_dict(item) for item in payload.get("tracks", [])),
                ball=ball,
                scene=scene,
                anchor=_anchor_from_dict(payload, hint),
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"malformed frameEvidence block: {exc}") from exc


def _hint_from_dict(payload: Mapping[str, Any]) -> EventHint:
    window = payload.get(_KEY_PASS2_WINDOW)
    return EventHint(
        event_time_sec=float(payload["eventTimeSec"]),
        pass1_confidence=float(payload["pass1Confidence"]),
        target_bbox_normalized=_bbox_or_none(payload.get("targetBboxNormalized")),
        is_shot=bool(payload.get("isShot")),
        is_ball_action=bool(payload.get("isBallAction")),
        is_goalkeeper_event=bool(payload.get("isGoalkeeperEvent")),
        window=Pass2Window.from_dict(window) if isinstance(window, Mapping) else None,
        actor_time_sec=_float_or_none(payload.get(_KEY_ACTOR_TIME)),
    )


def _float_or_none(value: Any) -> float | None:
    return None if value is None else float(value)


def _anchor_from_dict(payload: Mapping[str, Any], hint: EventHint) -> TimeRefinement | None:
    """The persisted time anchor (#205); ``None`` for a block written before #205."""
    if payload.get(_KEY_ANCHORED_TIME) is None:
        return None
    return TimeRefinement(
        pass1_time_sec=float(payload.get(_KEY_PASS1_TIME, hint.event_time_sec)),
        refined_time_sec=float(payload[_KEY_ANCHORED_TIME]),
        source=str(payload.get(_KEY_TIME_SOURCE) or TIME_SOURCE_PASS1),
        window=hint.search_window,
    )


@dataclass(frozen=True, slots=True)
class TimeRefinement:
    """Refined (anchored) action time, how it was found and the span that was searched."""

    pass1_time_sec: float
    refined_time_sec: float
    source: str
    window: Pass2Window
    """Searched span around ``pass1_time_sec``: the event's role window."""

    @classmethod
    def at_pass1(cls, hint: EventHint) -> TimeRefinement:
        """Keep the Pass 1 time (no release found, not a ball event, or anchoring off)."""
        return cls(hint.event_time_sec, hint.event_time_sec, TIME_SOURCE_PASS1, hint.search_window)

    @property
    def shift_sec(self) -> float:
        """Anchored minus Pass 1 time (negative: the release precedes the Pass 1 time)."""
        return self.refined_time_sec - self.pass1_time_sec


@dataclass(frozen=True, slots=True)
class RefinedCandidate:
    """Aggregated multi-frame score components of one eligible tracklet."""

    track_id: int
    spatial: float
    coverage: float
    possession: float
    origin: float
    team_bonus: float
    score: float

    @property
    def carrier(self) -> float:
        return POSSESSION_WEIGHT * self.possession + ORIGIN_WEIGHT * self.origin

    def to_dict(self) -> dict[str, Any]:
        return {
            _KEY_TRACK_ID: self.track_id,
            "spatial": round(self.spatial, SCORE_DIGITS),
            "coverage": round(self.coverage, SCORE_DIGITS),
            "possession": round(self.possession, SCORE_DIGITS),
            "origin": round(self.origin, SCORE_DIGITS),
            "carrier": round(self.carrier, SCORE_DIGITS),
            "teamBonus": round(self.team_bonus, SCORE_DIGITS),
            "score": self.score,
        }


@dataclass(frozen=True, slots=True)
class RefinedMatch:
    """Outcome of :func:`refine_match`."""

    time: TimeRefinement
    candidates: tuple[RefinedCandidate, ...] = ()
    ball_frames: int = 0

    @property
    def best(self) -> RefinedCandidate | None:
        """Top-scoring candidate; ``None`` when no candidate has any evidence (score 0)."""
        if not self.candidates:
            return None
        best = max(self.candidates, key=lambda c: (c.score, -c.track_id))
        return best if best.score > 0.0 else None

    @property
    def accepted(self) -> RefinedCandidate | None:
        """The pick that replaces the single-frame result: the best one if strong enough.

        The live matcher and the offline replay both read this property, so they cannot drift
        apart on the acceptance rule.
        """
        best = self.best
        return best if best is not None and best.score >= MIN_REFINED_SCORE else None

    @property
    def track_id(self) -> int | None:
        best = self.best
        return best.track_id if best is not None else None

    @property
    def is_tied(self) -> bool:
        best = self.best
        return best is not None and sum(c.score == best.score for c in self.candidates) > 1

    @property
    def margin(self) -> float | None:
        return runner_up_margin(c.score for c in self.candidates)

    @property
    def carrier_decisive(self) -> bool:
        """The pick is the clear ball carrier (would allow a shot auto-confirm after tuning)."""
        best = self.best
        if best is None or best.carrier < DECISIVE_CARRIER_SCORE:
            return False
        others = [c.carrier for c in self.candidates if c.track_id != best.track_id]
        return best.carrier - max(others, default=0.0) >= DECISIVE_CARRIER_MARGIN

    def to_dict(self) -> dict[str, Any]:
        return {
            "refinedTimeSec": round(self.time.refined_time_sec, SCORE_DIGITS),
            "timeSource": self.time.source,
            "searchBeforeSec": self.time.window.before_sec,
            "searchAfterSec": self.time.window.after_sec,
            "ballFrames": self.ball_frames,
            _KEY_TRACK_ID: self.track_id,
            "isTied": self.is_tied,
            "runnerUpMargin": self.margin,
            "carrierDecisive": self.carrier_decisive,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


@dataclass(slots=True)
class _CarrierVotes:
    possession: dict[int, int] = field(default_factory=dict)
    origin_track: int | None = None
    ball_frames: int = 0

    @property
    def has_carrier(self) -> bool:
        """At least one eligible tracklet held the ball, so carrier evidence exists."""
        return bool(self.possession)


def build_frame_evidence(
    hint: EventHint,
    frame_width: int,
    frame_height: int,
    tracklets: Sequence[Tracklet],
    ball_detections: Sequence[FrameDetection],
    team_by_track: Mapping[int, TeamEvidence],
    scene: SceneEvidence | None = None,
    anchor: TimeRefinement | None = None,
) -> FrameEvidence:
    """Collect per-frame boxes of every tracklet and the ball from a live tracking result.

    Args:
        hint: Pass 1 event time, confidence, actor box, event class and role window.
        frame_width: Native frame width in pixels.
        frame_height: Native frame height in pixels.
        tracklets: Tracklets of the Pass 2 window.
        ball_detections: Ball detections of the window; rejected ones are skipped.
        team_by_track: Full-window team evidence per track id, shared with the single-frame
            matcher (#205).
        scene: Scene-filter evidence of the window (see :func:`scene_evidence`).
        anchor: Time the live matcher used (#205), persisted for the debug record.
    """
    tracks = tuple(
        _track_evidence(tracklet, team_by_track.get(tracklet.track_id, _UNKNOWN_TEAM))
        for tracklet in tracklets
        if tracklet.observations
    )
    return FrameEvidence(
        hint, frame_width, frame_height, tracks, kept_ball_samples(ball_detections), scene, anchor
    )


def kept_ball_samples(ball_detections: Iterable[FrameDetection]) -> tuple[BoxSample, ...]:
    """Ball boxes the scene filter kept, as samples; rejected (suppressed) balls are skipped."""
    return tuple(_box_sample(det) for det in ball_detections if not det.suppressed)


def scene_evidence(tracking: TrackingResult) -> SceneEvidence:
    """Scene-filter evidence of a live tracking result: candidates, warps, excluded players."""
    water = tracking.water_mask
    return SceneEvidence(
        ball_candidates=_role_candidates(tracking, CanonicalRole.BALL, rejected_only=False),
        frame_warps=tuple(tracking.frame_warps),
        excluded_players=_role_candidates(tracking, CanonicalRole.PLAYER, rejected_only=True),
        water_mask_source=None if water is None else str(water.source),
        water_coverage=None if water is None else round(water.coverage, COVERAGE_DIGITS),
    )


def _role_candidates(
    tracking: TrackingResult, role: CanonicalRole, *, rejected_only: bool
) -> tuple[CandidateSample, ...]:
    detections = sorted(
        (
            det
            for det in tracking.all_detections
            if det.role == role and (det.suppressed or not rejected_only)
        ),
        key=lambda det: (det.video_time_sec, det.frame_index),
    )
    return tuple(
        CandidateSample(
            _box_sample(det),
            None if det.reject_reason is None else RejectReason(det.reject_reason),
        )
        for det in detections
    )


def _box_sample(det: FrameDetection) -> BoxSample:
    return BoxSample(det.frame_index, det.video_time_sec, det.bbox_xyxy, det.confidence)


_UNKNOWN_TEAM = TeamEvidence()


def _track_evidence(tracklet: Tracklet, team: TeamEvidence) -> TrackEvidence:
    return TrackEvidence(
        track_id=tracklet.track_id,
        samples=tuple(
            BoxSample(obs.frame_index, obs.video_time_sec, obs.bbox_xyxy, obs.confidence)
            for obs in tracklet.observations
        ),
        team_class=team.team_class,
        tracked_share=team.tracked_share,
        goalkeeper_evidence=team.goalkeeper_evidence,
        opponent_share=team.opponent_share,
        diagnostics=team.diagnostics,
    )


def refine_match(evidence: FrameEvidence) -> RefinedMatch:
    """Refine the event time and re-rank eligible tracklets over several frames.

    Opponent tracklets are never eligible; on a goalkeeper event only tracklets with
    goalkeeper evidence are. A tracklet without an observation in the aggregation window around
    the refined time is not a candidate, so the team bonus alone can never make it one. Ties are
    broken by the lower track id for determinism.
    """
    time = refine_event_time(evidence)
    refined_time = time.refined_time_sec
    eligible = [
        track
        for track in evidence.tracks
        if _is_eligible(track, evidence.hint) and _aggregation_window(track, refined_time)
    ]
    votes = _carrier_votes(evidence, eligible, refined_time)
    weights = _channel_weights(
        evidence.hint, votes, _has_spatial_samples(eligible, evidence.hint, refined_time)
    )
    candidates = tuple(
        _score_candidate(track, evidence, refined_time, votes, weights) for track in eligible
    )
    return RefinedMatch(time=time, candidates=candidates, ball_frames=votes.ball_frames)


def refine_event_time(evidence: FrameEvidence) -> TimeRefinement:
    """Return the ball-release / motion-onset time inside the event's role window, if visible.

    The search spans ``[t - before, t + after]`` of the hint's role window (#205), so a shot that
    Pass 1 timed at the impact still finds the release up to 4 s earlier. Without enough ball
    samples, or for events that are neither shot-class nor possession events, the Pass 1 time is
    kept.
    """
    hint = evidence.hint
    keep = TimeRefinement.at_pass1(hint)
    if not hint.refines_time:
        return keep
    start = hint.event_time_sec - keep.window.before_sec
    end = hint.event_time_sec + keep.window.after_sec
    samples = best_ball_per_frame(
        sample for sample in evidence.ball if start <= sample.video_time_sec <= end
    )
    if len(samples) < MIN_REFINE_BALL_SAMPLES:
        return keep
    onset = _motion_onset(samples, evidence.diagonal)
    if onset is None:
        return keep
    return TimeRefinement(hint.event_time_sec, onset, TIME_SOURCE_BALL_RELEASE, keep.window)


def best_ball_per_frame(samples: Iterable[BoxSample]) -> list[BoxSample]:
    """Keep the most confident ball box per frame, ordered by time."""
    best: dict[int, BoxSample] = {}
    for sample in samples:
        current = best.get(sample.frame_index)
        if current is None or sample.confidence > current.confidence:
            best[sample.frame_index] = sample
    return sorted(best.values(), key=lambda s: (s.video_time_sec, s.frame_index))


def _motion_onset(samples: Sequence[BoxSample], diagonal: float) -> float | None:
    """Start time of the segment with the largest speed increase that reaches release speed.

    A speed increase is only measured against the previous *observed* segment: the first
    segment, and the first one after a detection gap or an implausibly fast jump, have no known
    prior speed and can never be an onset. A ball already moving through the whole window
    therefore keeps the Pass 1 time.
    """
    best_time: float | None = None
    best_jump = 0.0
    previous_speed: float | None = None
    for first, second in zip(samples, samples[1:], strict=False):
        speed = segment_speed(first, second, diagonal)
        if speed is not None and previous_speed is not None and speed >= MIN_RELEASE_SPEED:
            jump = speed - previous_speed
            if jump > best_jump:
                best_jump, best_time = jump, first.video_time_sec
        previous_speed = speed
    return best_time


def segment_speed(first: BoxSample, second: BoxSample, diagonal: float) -> float | None:
    """Ball speed between two samples, or ``None`` when they are not one continuous flight.

    There is no link across a sampling gap longer than :data:`MAX_BALL_SAMPLE_GAP_SEC`, nor
    across a jump faster than :data:`MAX_BALL_SPEED`, which is a detection switching objects.
    """
    dt = second.video_time_sec - first.video_time_sec
    if dt <= 0.0 or dt > MAX_BALL_SAMPLE_GAP_SEC:
        return None
    speed = _center_distance(first.bbox, second.bbox) / diagonal / dt
    return speed if speed <= MAX_BALL_SPEED else None


def _is_eligible(track: TrackEvidence, hint: EventHint) -> bool:
    if track.team_class == TeamClass.OPPONENT:
        return False
    return track.goalkeeper_evidence or not hint.is_goalkeeper_event


def _carrier_votes(
    evidence: FrameEvidence, eligible: Sequence[TrackEvidence], refined_time: float
) -> _CarrierVotes:
    """Count which eligible tracklet holds the ball before release and where the ball starts."""
    votes = _CarrierVotes()
    window = best_ball_per_frame(
        sample
        for sample in evidence.ball
        if refined_time - CARRIER_BEFORE_SEC <= sample.video_time_sec <= refined_time
    )
    votes.ball_frames = len(window)
    for ball in window:
        holder = _nearest_holder(ball, eligible)
        if holder is not None:
            votes.possession[holder] = votes.possession.get(holder, 0) + 1
    if window:
        votes.origin_track = _nearest_holder(window[-1], eligible)
    return votes


def _nearest_holder(ball: BoxSample, eligible: Sequence[TrackEvidence]) -> int | None:
    """Eligible track closest to the ball on its frame, within the carrier radius.

    Equal distances go to the lower track id so the vote never depends on iteration order.
    """
    best: tuple[float, int] | None = None
    for track in eligible:
        sample = _sample_on_frame(track, ball.frame_index)
        if sample is None:
            continue
        candidate = (_ball_player_distance(ball.bbox, sample.bbox), track.track_id)
        if candidate[0] <= CARRIER_RADIUS_BOX_HEIGHTS and (best is None or candidate < best):
            best = candidate
    return best[1] if best is not None else None


def _score_candidate(
    track: TrackEvidence,
    evidence: FrameEvidence,
    refined_time: float,
    votes: _CarrierVotes,
    weights: tuple[float, float],
) -> RefinedCandidate:
    """Score one tracklet: weighted spatial and carrier evidence, then the team bonus.

    The score is the evidence plus a team bonus that scales with that evidence, so a tracklet
    without any evidence scores exactly 0 and can never be picked on its team class alone.
    """
    window = _aggregation_window(track, refined_time)
    spatial = _mean_spatial(_spatial_window(track, window, evidence.hint), evidence)
    coverage = _coverage(window, evidence, refined_time)
    held = votes.possession.get(track.track_id, 0)
    possession = held / votes.ball_frames if votes.ball_frames else 0.0
    origin = 1.0 if votes.origin_track == track.track_id else 0.0
    carrier = POSSESSION_WEIGHT * possession + ORIGIN_WEIGHT * origin
    spatial_weight, carrier_weight = weights
    support = spatial_weight * spatial + carrier_weight * carrier
    team_bonus = _team_bonus(track, support)
    return RefinedCandidate(
        track.track_id,
        spatial,
        coverage,
        possession,
        origin,
        team_bonus,
        round(support + team_bonus, SCORE_DIGITS),
    )


_TEAM_CLASSES_WITH_BONUS = frozenset({TeamClass.TRACKED, TeamClass.GOALKEEPER})


def _team_bonus(track: TrackEvidence, support: float) -> float:
    """Bonus of a tracked-team tracklet, scaled down while its own evidence is thin."""
    if track.team_class not in _TEAM_CLASSES_WITH_BONUS:
        return 0.0
    return TRACKED_TEAM_BONUS * track.tracked_share * min(1.0, support / TEAM_BONUS_FULL_EVIDENCE)


def _has_spatial_samples(
    eligible: Sequence[TrackEvidence], hint: EventHint, refined_time: float
) -> bool:
    """True when some eligible tracklet has samples in the window scored against the box."""
    return any(
        _spatial_window(track, _aggregation_window(track, refined_time), hint) for track in eligible
    )


def _channel_weights(
    hint: EventHint, votes: _CarrierVotes, has_spatial_samples: bool = True
) -> tuple[float, float]:
    """Spatial and carrier weights, renormalised over the evidence channels that exist.

    There is no spatial channel without a Pass 1 box, or when no eligible tracklet has a sample
    in the window scored against the box (e.g. an ``actor_time_sec`` that falls in a gap of the
    tracks, #213). Without any tracklet holding the ball there is no carrier channel. A channel
    with no evidence is dropped and the remaining weights are rescaled to sum to 1, so the
    surviving channel carries the whole score instead of being diluted by a weight that has
    nothing behind it. Without either channel every score is 0 and the single-frame result
    stands.
    """
    spatial_weight, carrier_weight = _weights(hint)
    if hint.target_bbox_normalized is None or not has_spatial_samples:
        spatial_weight = 0.0
    if not votes.has_carrier:
        carrier_weight = 0.0
    total = spatial_weight + carrier_weight
    if total <= 0.0:
        return 0.0, 0.0
    return spatial_weight / total, carrier_weight / total


def _in_aggregation_window(time_sec: float, refined_time: float) -> bool:
    return refined_time - AGGREGATE_BEFORE_SEC <= time_sec <= refined_time + AGGREGATE_AFTER_SEC


def _aggregation_window(track: TrackEvidence, refined_time: float) -> list[BoxSample]:
    """The tracklet's samples inside ``[t_ref - 1.0 s, t_ref + 0.5 s]``."""
    return [s for s in track.samples if _in_aggregation_window(s.video_time_sec, refined_time)]


def _spatial_window(
    track: TrackEvidence, window: list[BoxSample], hint: EventHint
) -> list[BoxSample]:
    """Samples compared with the actor box: around the time it was localized at (#213)."""
    if hint.actor_time_sec is None:
        return window
    return _aggregation_window(track, hint.actor_time_sec)


def _frames(samples: Sequence[BoxSample]) -> set[int]:
    return {sample.frame_index for sample in samples}


def _coverage(window: Sequence[BoxSample], evidence: FrameEvidence, refined_time: float) -> float:
    """Share of the window's sampled frames on which the tracklet is observed."""
    frames = {
        sample.frame_index
        for track in evidence.tracks
        for sample in track.samples
        if _in_aggregation_window(sample.video_time_sec, refined_time)
    }
    return len(_frames(window)) / len(frames) if frames else 0.0


def _weights(hint: EventHint) -> tuple[float, float]:
    if hint.is_shot:
        return SHOT_SPATIAL_WEIGHT, SHOT_CARRIER_WEIGHT
    return DEFAULT_SPATIAL_WEIGHT, DEFAULT_CARRIER_WEIGHT


def _mean_spatial(window: Sequence[BoxSample], evidence: FrameEvidence) -> float:
    """Mean IoU/proximity score of the tracklet against the Pass 1 box over the window."""
    target = evidence.hint.target_bbox_normalized
    if target is None or not window:
        return 0.0
    width, height = evidence.frame_width, evidence.frame_height
    target_px = (target[0] * width, target[1] * height, target[2] * width, target[3] * height)
    total = 0.0
    for sample in window:
        norm_dist = _center_distance(target_px, sample.bbox) / evidence.diagonal
        proximity = max(0.0, 1.0 - norm_dist * PROXIMITY_DISTANCE_GAIN)
        total += _bbox_iou(target_px, sample.bbox) * IOU_WEIGHT + proximity * PROXIMITY_WEIGHT
    return total / len(window)


def _sample_on_frame(track: TrackEvidence, frame_index: int) -> BoxSample | None:
    return next((s for s in track.samples if s.frame_index == frame_index), None)


def _ball_player_distance(ball: BBox, player: BBox) -> float:
    """Distance from the ball center to the player box, in player box heights."""
    cx, cy = _bbox_center(ball)
    x1, y1, x2, y2 = player
    dx = max(x1 - cx, 0.0, cx - x2)
    dy = max(y1 - cy, 0.0, cy - y2)
    return hypot(dx, dy) / max(1.0, y2 - y1)


def _center_distance(first: BBox, second: BBox) -> float:
    ax, ay = _bbox_center(first)
    bx, by = _bbox_center(second)
    return hypot(ax - bx, ay - by)


def _bbox_or_none(value: Any) -> tuple[float, float, float, float] | None:
    if value is None:
        return None
    box = [float(item) for item in value]
    if len(box) != 4:
        raise ValueError(f"targetBboxNormalized must have 4 values, got {len(box)}.")
    return box[0], box[1], box[2], box[3]
