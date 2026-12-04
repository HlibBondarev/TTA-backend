"""Multi-frame actor matching with event-time refinement and ball-carrier evidence (#183).

Phase 1 of #183. The single-frame :class:`~video_analyzer.pass2.actor_matcher.ActorMatcher`
stays the default. This module adds a refined re-ranking that runs only when
``Settings.pass2_refined_actor_matching`` is on. All thresholds below are **provisional**: they
will be tuned on the persisted per-frame evidence of the v4 control run before the flag is
enabled.

The functions here are pure and work on :class:`FrameEvidence`, which can be built either from a
live :class:`~video_analyzer.pass2.tracker.TrackingResult` or from the ``frameEvidence`` block of
an ``event_NNN_pass2.json`` record. The live pipeline and the offline replay therefore share one
implementation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from math import hypot
from typing import Any

from video_analyzer.pass2.auto_confirm_gates import runner_up_margin
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pass2.tracker import BBox, FrameDetection, Tracklet, _bbox_center, _bbox_iou

FRAME_EVIDENCE_SCHEMA_VERSION: int = 1
"""Version of the persisted ``frameEvidence`` block; bump it on any incompatible change."""

# --- Event-time refinement (provisional) ---------------------------------------------------
REFINE_HALF_WINDOW_SEC: float = 1.5
"""Search half-window around the Pass 1 time when Pass 1 is confident."""
REFINE_WIDE_HALF_WINDOW_SEC: float = 2.5
"""Search half-window when Pass 1 confidence is low (the whole default Pass 2 window)."""
LOW_PASS1_CONFIDENCE: float = 0.6
"""Pass 1 confidence below which the wide refinement window is used."""
MIN_REFINE_BALL_SAMPLES: int = 3
"""Ball samples needed inside the search window before the time is refined."""
MAX_BALL_SAMPLE_GAP_SEC: float = 0.75
"""Consecutive ball samples further apart than this are not linked into a motion segment."""
MIN_RELEASE_SPEED: float = 0.25
"""Ball speed, in frame diagonals per second, that counts as a release / motion onset."""

# --- Multi-frame aggregation and ball-carrier evidence (provisional) ------------------------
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
NO_HINT_COVERAGE_WEIGHT: float = 0.30
"""Without a Pass 1 box, frame coverage near the refined time replaces the spatial term."""
IOU_WEIGHT: float = 0.55
PROXIMITY_WEIGHT: float = 0.35
PROXIMITY_DISTANCE_GAIN: float = 4.0
TRACKED_TEAM_BONUS: float = 0.15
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

    def to_dict(self) -> dict[str, Any]:
        return {
            _KEY_TRACK_ID: self.track_id,
            _KEY_TEAM_CLASS: str(self.team_class),
            "trackedShare": float(self.tracked_share),
            "goalkeeperEvidence": self.goalkeeper_evidence,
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
        )


@dataclass(frozen=True, slots=True)
class EventHint:
    """What Pass 1 said about the event, persisted so a replay is self-contained."""

    event_time_sec: float
    pass1_confidence: float
    target_bbox_normalized: tuple[float, float, float, float] | None
    is_shot: bool
    is_ball_action: bool
    is_goalkeeper_event: bool

    @property
    def refines_time(self) -> bool:
        """Event-time refinement applies to shot-class and possession events only."""
        return self.is_shot or self.is_ball_action


@dataclass(frozen=True, slots=True)
class FrameEvidence:
    """Per-frame tracklet and ball boxes of one Pass 2 window."""

    hint: EventHint
    frame_width: int
    frame_height: int
    tracks: tuple[TrackEvidence, ...] = ()
    ball: tuple[BoxSample, ...] = ()

    @property
    def diagonal(self) -> float:
        return max(1.0, hypot(self.frame_width, self.frame_height))

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable ``frameEvidence`` block."""
        hint = self.hint
        return {
            "schemaVersion": FRAME_EVIDENCE_SCHEMA_VERSION,
            "eventTimeSec": hint.event_time_sec,
            "pass1Confidence": hint.pass1_confidence,
            "targetBboxNormalized": (
                list(hint.target_bbox_normalized) if hint.target_bbox_normalized else None
            ),
            "isShot": hint.is_shot,
            "isBallAction": hint.is_ball_action,
            "isGoalkeeperEvent": hint.is_goalkeeper_event,
            "frameWidth": self.frame_width,
            "frameHeight": self.frame_height,
            "tracks": [track.to_dict() for track in self.tracks],
            "ball": [sample.to_dict() for sample in self.ball],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> FrameEvidence:
        """Parse a persisted ``frameEvidence`` block.

        Raises:
            ValueError: On an unknown schema version or a malformed block.
        """
        version = payload.get("schemaVersion")
        if version != FRAME_EVIDENCE_SCHEMA_VERSION:
            raise ValueError(f"unsupported frameEvidence schemaVersion: {version!r}")
        try:
            target = payload.get("targetBboxNormalized")
            hint = EventHint(
                event_time_sec=float(payload["eventTimeSec"]),
                pass1_confidence=float(payload["pass1Confidence"]),
                target_bbox_normalized=_bbox_or_none(target),
                is_shot=bool(payload.get("isShot")),
                is_ball_action=bool(payload.get("isBallAction")),
                is_goalkeeper_event=bool(payload.get("isGoalkeeperEvent")),
            )
            return cls(
                hint=hint,
                frame_width=int(payload["frameWidth"]),
                frame_height=int(payload["frameHeight"]),
                tracks=tuple(TrackEvidence.from_dict(item) for item in payload.get("tracks", [])),
                ball=tuple(BoxSample.from_dict(item) for item in payload.get("ball", [])),
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f"malformed frameEvidence block: {exc}") from exc


@dataclass(frozen=True, slots=True)
class TimeRefinement:
    """Refined action time and how it was found."""

    refined_time_sec: float
    source: str
    search_half_window_sec: float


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
        if not self.candidates:
            return None
        return max(self.candidates, key=lambda c: (c.score, -c.track_id))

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
            "searchHalfWindowSec": self.time.search_half_window_sec,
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


def build_frame_evidence(
    hint: EventHint,
    frame_width: int,
    frame_height: int,
    tracklets: Sequence[Tracklet],
    ball_detections: Sequence[FrameDetection],
    team_by_track: Mapping[int, tuple[TeamClass, float, bool]],
) -> FrameEvidence:
    """Collect per-frame boxes of every tracklet and the ball from a live tracking result.

    Args:
        hint: Pass 1 event time, confidence, actor box and event class.
        frame_width: Native frame width in pixels.
        frame_height: Native frame height in pixels.
        tracklets: Tracklets of the Pass 2 window.
        ball_detections: Ball detections of the window.
        team_by_track: ``(team_class, tracked_share, goalkeeper_evidence)`` per track id.
    """
    tracks = tuple(
        _track_evidence(tracklet, team_by_track.get(tracklet.track_id, _UNKNOWN_TEAM))
        for tracklet in tracklets
        if tracklet.observations
    )
    ball = tuple(
        BoxSample(det.frame_index, det.video_time_sec, det.bbox_xyxy, det.confidence)
        for det in ball_detections
        if not det.suppressed
    )
    return FrameEvidence(hint, frame_width, frame_height, tracks, ball)


_UNKNOWN_TEAM: tuple[TeamClass, float, bool] = (TeamClass.UNKNOWN, 0.0, False)


def _track_evidence(tracklet: Tracklet, team: tuple[TeamClass, float, bool]) -> TrackEvidence:
    team_class, tracked_share, goalkeeper_evidence = team
    return TrackEvidence(
        track_id=tracklet.track_id,
        samples=tuple(
            BoxSample(obs.frame_index, obs.video_time_sec, obs.bbox_xyxy, obs.confidence)
            for obs in tracklet.observations
        ),
        team_class=team_class,
        tracked_share=tracked_share,
        goalkeeper_evidence=goalkeeper_evidence,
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
    candidates = tuple(_score_candidate(track, evidence, refined_time, votes) for track in eligible)
    return RefinedMatch(time=time, candidates=candidates, ball_frames=votes.ball_frames)


def refine_event_time(evidence: FrameEvidence) -> TimeRefinement:
    """Return the ball-release / motion-onset time near the Pass 1 time, if one is visible.

    The search window is wider when Pass 1 confidence is low. Without enough ball samples, or
    for events that are neither shot-class nor possession events, the Pass 1 time is kept.
    """
    hint = evidence.hint
    half = (
        REFINE_WIDE_HALF_WINDOW_SEC
        if hint.pass1_confidence < LOW_PASS1_CONFIDENCE
        else REFINE_HALF_WINDOW_SEC
    )
    keep = TimeRefinement(hint.event_time_sec, TIME_SOURCE_PASS1, half)
    if not hint.refines_time:
        return keep
    samples = _best_ball_per_frame(
        sample
        for sample in evidence.ball
        if abs(sample.video_time_sec - hint.event_time_sec) <= half
    )
    if len(samples) < MIN_REFINE_BALL_SAMPLES:
        return keep
    onset = _motion_onset(samples, evidence.diagonal)
    if onset is None:
        return keep
    return TimeRefinement(onset, TIME_SOURCE_BALL_RELEASE, half)


def _best_ball_per_frame(samples: Iterable[BoxSample]) -> list[BoxSample]:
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
    segment, and the first one after a detection gap, have no known prior speed and can never
    be an onset. A ball already moving through the whole window therefore keeps the Pass 1 time.
    """
    best_time: float | None = None
    best_jump = 0.0
    previous_speed: float | None = None
    for first, second in zip(samples, samples[1:], strict=False):
        dt = second.video_time_sec - first.video_time_sec
        if dt <= 0.0 or dt > MAX_BALL_SAMPLE_GAP_SEC:
            previous_speed = None
            continue
        speed = _center_distance(first.bbox, second.bbox) / diagonal / dt
        if previous_speed is not None and speed >= MIN_RELEASE_SPEED:
            jump = speed - previous_speed
            if jump > best_jump:
                best_jump, best_time = jump, first.video_time_sec
        previous_speed = speed
    return best_time


def _is_eligible(track: TrackEvidence, hint: EventHint) -> bool:
    if track.team_class == TeamClass.OPPONENT:
        return False
    return track.goalkeeper_evidence or not hint.is_goalkeeper_event


def _carrier_votes(
    evidence: FrameEvidence, eligible: Sequence[TrackEvidence], refined_time: float
) -> _CarrierVotes:
    """Count which eligible tracklet holds the ball before release and where the ball starts."""
    votes = _CarrierVotes()
    window = _best_ball_per_frame(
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
    track: TrackEvidence, evidence: FrameEvidence, refined_time: float, votes: _CarrierVotes
) -> RefinedCandidate:
    window = _aggregation_window(track, refined_time)
    spatial = _mean_spatial(window, evidence)
    coverage = _coverage(window, evidence, refined_time)
    held = votes.possession.get(track.track_id, 0)
    possession = held / votes.ball_frames if votes.ball_frames else 0.0
    origin = 1.0 if votes.origin_track == track.track_id else 0.0
    team_bonus = 0.0
    if track.team_class in _TEAM_CLASSES_WITH_BONUS:
        team_bonus = TRACKED_TEAM_BONUS * track.tracked_share
    has_hint = evidence.hint.target_bbox_normalized is not None
    spatial_term = spatial if has_hint else coverage * NO_HINT_COVERAGE_WEIGHT
    spatial_weight, carrier_weight = _weights(evidence.hint)
    carrier = POSSESSION_WEIGHT * possession + ORIGIN_WEIGHT * origin
    raw = spatial_weight * spatial_term + carrier_weight * carrier + team_bonus
    return RefinedCandidate(
        track.track_id, spatial, coverage, possession, origin, team_bonus, round(raw, SCORE_DIGITS)
    )


_TEAM_CLASSES_WITH_BONUS = frozenset({TeamClass.TRACKED, TeamClass.GOALKEEPER})


def _in_aggregation_window(time_sec: float, refined_time: float) -> bool:
    return refined_time - AGGREGATE_BEFORE_SEC <= time_sec <= refined_time + AGGREGATE_AFTER_SEC


def _aggregation_window(track: TrackEvidence, refined_time: float) -> list[BoxSample]:
    """The tracklet's samples inside ``[t_ref - 1.0 s, t_ref + 0.5 s]``."""
    return [s for s in track.samples if _in_aggregation_window(s.video_time_sec, refined_time)]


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
