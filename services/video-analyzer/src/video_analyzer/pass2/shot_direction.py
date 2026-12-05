"""``SHOT_DIRECTION_INCONSISTENT``: a shot whose ball flies away from its target goal (#207).

Pass 1 times a shot at the impact, rebound or save, 1.5-2.0 s after the release, and the time
anchoring finds the ball release inside the shot's role window. Between the two, the ball's last
*sustained flight* is the shot itself; any earlier flight is the build-up pass. When that flight
moves away from the goal the shot is aimed at (the attacked goal of the resolved match
orientation, for a shot of the tracked team) fast enough, the event is an ordinary pass that
Pass 1 labelled a shot.

The check only ever adds a review reason: the event is flagged, never dropped or relabelled.
It is evaluated only with an anchored release (``BALL_RELEASE``), a resolved orientation and a
sustained flight, so missing evidence never flags a shot. A sustained flight needs several
consecutive linked ball segments in one horizontal direction, because a single fast segment is
often the detection jumping to another ball-like object.

The functions are pure and take ball samples, so the live pipeline (kept ball detections) and the
offline replay (the persisted ``frameEvidence`` block) share one implementation.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from math import hypot
from typing import Any

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.refined_matching import (
    TIME_SOURCE_BALL_RELEASE,
    BoxSample,
    TimeRefinement,
    best_ball_per_frame,
    segment_speed,
)
from video_analyzer.sport.profile import Pass2GuardrailSpec, SportProfile

SIDE_LEFT = "left"
SIDE_RIGHT = "right"
_EXPECTED_DEFENDED = "defended"
_TIME_TOLERANCE_SEC = 1e-6
_SPEED_DIGITS = 4


class ShotDirectionStatus(StrEnum):
    """Whether the shot direction could be judged, and why not."""

    EVALUATED = "EVALUATED"
    NO_RELEASE = "NO_RELEASE"
    """The time anchoring found no ball release; the Pass 1 time was kept."""
    NO_TARGET_SIDE = "NO_TARGET_SIDE"
    """The match orientation is unresolved or the event has no goal-side rule."""
    NO_FLIGHT = "NO_FLIGHT"
    """No sustained ball flight starts between the release and the Pass 1 time."""


@dataclass(frozen=True, slots=True)
class FlightLeg:
    """A sustained ball flight: consecutive linked segments in one horizontal direction."""

    start_sec: float
    end_sec: float
    segments: int
    x_speed: float
    """Horizontal speed in frame diagonals per second; positive towards the right."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "startSec": self.start_sec,
            "endSec": self.end_sec,
            "segments": self.segments,
            "xSpeed": round(self.x_speed, _SPEED_DIGITS),
        }


@dataclass(frozen=True, slots=True)
class ShotDirectionCheck:
    """Outcome of :func:`check_shot_direction` for one shot-class event."""

    status: ShotDirectionStatus
    target_side: str | None = None
    leg: FlightLeg | None = None
    away_speed: float | None = None
    """Speed of the flight away from the target goal (negative: towards it)."""
    inconsistent: bool = False

    def to_debug_dict(self) -> dict[str, Any]:
        """JSON-serializable decision for the Pass 2 debug record."""
        return {
            "status": str(self.status),
            "targetSide": self.target_side,
            "flight": self.leg.to_dict() if self.leg is not None else None,
            "awaySpeed": None if self.away_speed is None else round(self.away_speed, _SPEED_DIGITS),
            "inconsistent": self.inconsistent,
        }


def target_goal_side(candidate: Pass1EventCandidate, profile: SportProfile) -> str | None:
    """The goal a shot-class event is aimed at, from its goal-side rule and the orientation.

    Only the resolved match orientation (``orientation_defended_side``) is used; ``None`` when it
    is unresolved or the event has no goal-side rule.
    """
    rule = profile.goal_side_rules.get(candidate.definition.event_definition_id)
    defended = candidate.orientation_defended_side
    if rule is None or defended not in (SIDE_LEFT, SIDE_RIGHT):
        return None
    if rule.expected_goal == _EXPECTED_DEFENDED:
        return defended
    return SIDE_RIGHT if defended == SIDE_LEFT else SIDE_LEFT


def candidate_shot_direction(
    candidate: Pass1EventCandidate,
    profile: SportProfile,
    balls: Sequence[BoxSample],
    anchor: TimeRefinement | None,
    frame_size: tuple[int, int],
) -> ShotDirectionCheck | None:
    """The shot-direction check of a Pass 2 event; ``None`` for a non-shot or goalkeeper event."""
    event_id = candidate.definition.event_definition_id
    if not candidate.definition.is_shot or profile.is_goalkeeper_event(event_id):
        return None
    diagonal = max(1.0, hypot(frame_size[0], frame_size[1]))
    target = target_goal_side(candidate, profile)
    return check_shot_direction(balls, anchor, target, diagonal, profile.pass2_guardrails)


def check_shot_direction(
    balls: Sequence[BoxSample],
    anchor: TimeRefinement | None,
    target_side: str | None,
    diagonal: float,
    spec: Pass2GuardrailSpec,
) -> ShotDirectionCheck:
    """Judge whether the shot's last sustained flight moves away from its target goal.

    Args:
        balls: Kept ball samples of the Pass 2 window (several per frame are allowed).
        anchor: Time anchoring result; only a ``BALL_RELEASE`` anchor is judged.
        target_side: Goal the shot is aimed at (see :func:`target_goal_side`).
        diagonal: Frame diagonal in pixels; speeds are in diagonals per second.
        spec: Guardrail thresholds of the sport profile.
    """
    if anchor is None or anchor.source != TIME_SOURCE_BALL_RELEASE:
        return ShotDirectionCheck(ShotDirectionStatus.NO_RELEASE, target_side)
    if target_side not in (SIDE_LEFT, SIDE_RIGHT):
        return ShotDirectionCheck(ShotDirectionStatus.NO_TARGET_SIDE)
    leg = shot_flight(balls, anchor, diagonal, spec)
    if leg is None:
        return ShotDirectionCheck(ShotDirectionStatus.NO_FLIGHT, target_side)
    towards = leg.x_speed if target_side == SIDE_RIGHT else -leg.x_speed
    away_speed = -towards
    return ShotDirectionCheck(
        ShotDirectionStatus.EVALUATED,
        target_side,
        leg,
        away_speed,
        inconsistent=away_speed >= spec.shot_away_min_speed,
    )


def shot_flight(
    balls: Sequence[BoxSample],
    anchor: TimeRefinement,
    diagonal: float,
    spec: Pass2GuardrailSpec,
) -> FlightLeg | None:
    """The last sustained flight starting between the anchored release and the Pass 1 time."""
    start = anchor.refined_time_sec - _TIME_TOLERANCE_SEC
    end = anchor.pass1_time_sec + _TIME_TOLERANCE_SEC
    legs = [leg for leg in flight_legs(balls, diagonal, spec) if start <= leg.start_sec <= end]
    return max(legs, key=lambda leg: leg.start_sec, default=None)


def flight_legs(
    balls: Sequence[BoxSample], diagonal: float, spec: Pass2GuardrailSpec
) -> list[FlightLeg]:
    """Every sustained flight of the ball, in time order.

    A flight is a run of consecutive linked segments (no sampling gap, no implausible jump; see
    :func:`~video_analyzer.pass2.refined_matching.segment_speed`), each at least
    ``shot_flight_min_speed`` fast and moving in the same horizontal direction. Runs shorter than
    ``shot_flight_min_segments`` are not flights.
    """
    samples = best_ball_per_frame(balls)
    runs: list[list[BoxSample]] = []
    current: list[BoxSample] = []
    current_sign = 0
    for first, second in zip(samples, samples[1:], strict=False):
        sign = _flight_sign(first, second, diagonal, spec)
        if sign != 0 and sign == current_sign:
            current.append(second)
            continue
        runs.append(current)
        current, current_sign = ([first, second], sign) if sign != 0 else ([], 0)
    runs.append(current)
    return [_leg(run, diagonal) for run in runs if len(run) - 1 >= spec.shot_flight_min_segments]


def _flight_sign(
    first: BoxSample, second: BoxSample, diagonal: float, spec: Pass2GuardrailSpec
) -> int:
    """``+1``/``-1`` for a fast linked segment moving right/left; ``0`` when it is no flight."""
    speed = segment_speed(first, second, diagonal)
    if speed is None or speed < spec.shot_flight_min_speed:
        return 0
    dx = _center_x(second) - _center_x(first)
    if dx == 0.0:
        return 0
    return 1 if dx > 0.0 else -1


def _leg(run: Sequence[BoxSample], diagonal: float) -> FlightLeg:
    first, last = run[0], run[-1]
    duration = last.video_time_sec - first.video_time_sec
    x_speed = (_center_x(last) - _center_x(first)) / diagonal / duration
    return FlightLeg(first.video_time_sec, last.video_time_sec, len(run) - 1, x_speed)


def _center_x(sample: BoxSample) -> float:
    return (sample.bbox[0] + sample.bbox[2]) / 2.0
