"""Sport profiles isolating sport-specific vocabulary and role logic from the core pipeline."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.events import EventDefinition, build_event_catalog
from video_analyzer.sport.ids import EventDefinitionId, PositionId, SportId

if TYPE_CHECKING:
    from video_analyzer.schemas.request import EventDefinitionSnapshot, LineupEntry


_DEFAULT_PERIOD_BREAK_SEC: float = 120.0
_WATER_POLO_HALF_TIME_BREAK_SEC: float = 180.0
_WATER_POLO_SWIM_OFF_LEAD_SEC: float = 15.0
# The period clock starts on the first ball touch, about 7-8 s after the sprint whistle.
_WATER_POLO_FIRST_TOUCH_OFFSET_SEC: float = 7.5
# v3 ground truth: real stoppages last at least 15.5 s; fake Pass 1 pairs lasted 5-6 s.
_WATER_POLO_MIN_STOPPAGE_SEC: float = 7.0
_WATER_POLO_SUSPECT_STOPPAGE_SEC: float = 15.0
# v4: the verifier saw live play at 0.90-0.95 at the dropped ends of three fake stoppages.
_WATER_POLO_LIVE_PLAY_CONTRADICTION_CONFIDENCE: float = 0.8
# World Aquatics: teams change ends at half-time, i.e. after period 2.
_WATER_POLO_ENDS_SWAP_AFTER_PERIOD: int = 2
# isLeadToGoal windows in active play time (#178). The disciplinary window absorbs foul-call
# delays, the 5 m penalty setup and Pass 1 timestamp jitter.
_WATER_POLO_LIVE_PLAY_LEAD_SEC: float = 12.0
_WATER_POLO_DISCIPLINARY_LEAD_SEC: float = 25.0
# World Aquatics: an excluded player sits out 18 s of active play. A goalkeeper excluded that
# recently is not the one guarding the goal, so its conceded goals and saves go to review (#180).
# Only the fallback for a snapshot without penaltyDurationSeconds (#282).
_WATER_POLO_EXCLUSION_LOOKBACK_SEC: float = 18.0
# Verifier clip windows (#181). Generic clips: events are judged mostly by what led up to them,
# anchors by what follows.
_DEFAULT_EVENT_PRE_SEC: float = 3.0
_DEFAULT_EVENT_POST_SEC: float = 2.0
_DEFAULT_ANCHOR_PRE_SEC: float = 2.0
_DEFAULT_ANCHOR_POST_SEC: float = 3.0
# A goal clip runs on long enough to show the post-goal stoppage cues (ball in the net, goal
# signal, goalkeeper retrieving the ball, both teams returning to their halves) that confirm the
# goal (#212). The centre restart comes 15-50 s after the goal and is normally NOT in the clip.
_WATER_POLO_GOAL_CLIP_POST_SEC: float = 12.0
# Steal, save and other possession changes: who controls the ball afterwards decides the label.
_WATER_POLO_POSSESSION_CLIP_POST_SEC: float = 4.0
# PeriodStart: from the sprint whistle to the first ball touch.
_WATER_POLO_PERIOD_START_CLIP_POST_SEC: float = 12.0
# StoppageStart: long enough to see whether play continues after the whistle (#211).
_WATER_POLO_STOPPAGE_START_CLIP_POST_SEC: float = 8.0
# StoppageEnd: long enough to see a restart that Pass 1 timed too early.
_WATER_POLO_STOPPAGE_END_CLIP_PRE_SEC: float = 3.0
_WATER_POLO_STOPPAGE_END_CLIP_POST_SEC: float = 15.0
# Largest forward re-timing of an anchor by the verifier.
_DEFAULT_MAX_RETIME_SEC: float = 30.0
# A goal's own stoppage starts within this window around the goal (the goal whistle). Shots and
# goals are timestamped at ball release (#212); the goal whistle follows 0.5-2.5 s later, well
# inside the +5 s bound (widen to +6 s only if a full-match run shows misses).
_WATER_POLO_GOAL_STOPPAGE_PRE_SEC: float = 1.0
_WATER_POLO_GOAL_STOPPAGE_POST_SEC: float = 5.0
# A goal whose stoppage the verifier rejected at or above this confidence is dropped; a weaker
# rejection only sends the goal to review.
_WATER_POLO_GOAL_STOPPAGE_DROP_CONFIDENCE: float = 0.8
# A goal stoppage runs until the centre restart (#236). v5: a false goal had a 9 s stoppage, while
# a real goal (1988.5 s) and two false ones had 13-14 s, so only stoppages below this minimum
# drop their goal; from here up to the suspect duration the goal is only sent to review.
_WATER_POLO_MIN_GOAL_STOPPAGE_SEC: float = 11.0
# Pass 2 role window of shot-class events and goals (#205). Pass 1 times them 1.5-2.0 s late, at
# the impact, rebound or save, so the window reaches back far enough to hold the ball release.
_WATER_POLO_SHOT_PASS2_BEFORE_SEC: float = 4.0
_WATER_POLO_SHOT_PASS2_AFTER_SEC: float = 1.5
# Goal back-tracking clip (#182): the action that caused a goal happens in the 10 s before it.
_WATER_POLO_GOAL_BACKTRACK_PRE_SEC: float = 10.0
_WATER_POLO_GOAL_BACKTRACK_POST_SEC: float = 1.0
# Post-verification near-duplicate suppression (#203). v4: the same action re-detected 0.5-1.5 s
# apart survived Pass 1 deduplication (same-chunk pairs, mixed relative/absolute zones).
_WATER_POLO_DUPLICATE_WINDOW_SEC: float = 1.5
# A goalkeeper save and a field player's steal of the rebound ~1 s later are two real actions:
# they collapse only as one moment re-detected in overlapping chunks, at most this far apart.
_WATER_POLO_SAVE_STEAL_DUPLICATE_WINDOW_SEC: float = 0.5
# Water polo shot outcome rule shared by the Pass 1 and verifier prompts (#212).
_SHOT_OUTCOME_RULE: str = (
    "`Shot on Goal` vs `Shot Blocked` vs `Missed Shot` vs `Goal`: a confirmed goal-line crossing "
    "always wins. A shot that hits the goalpost or crossbar and does NOT cross the goal line (it "
    "rebounds back into play or goes out) or is saved by the goalkeeper is a `Shot on Goal`, "
    "NEVER a `Missed Shot` and NEVER a `Goal`. A shot that deflects off the goalpost or crossbar "
    "and crosses the goal line into the net is a `Goal`. A shot that is blocked or deflected away "
    "from the goal by an opponent field player before it reaches the goalkeeper or the goal frame "
    "is a `Shot Blocked`, NEVER a `Missed Shot`. A shot that clearly misses wide or over the goal "
    "frame without being saved by the goalkeeper or blocked by a field player is a `Missed Shot`."
)
_SHOT_TIMING_TITLE: str = "Shot And Goal Timestamps"
_SHOT_OUTCOME_TITLE: str = "Shot Outcome And Timing"


class UnsupportedSnapshotError(ValueError):
    """The snapshot references a sport or event definitions outside the system catalog."""


@dataclass(frozen=True, slots=True)
class CapZoneGeometry:
    """Fractions describing where a player's cap/head sits inside the detector box.

    Attributes:
        top_fraction: Share of the box height, measured from the top, covered by the zone.
        horizontal_inset: Share of the box width trimmed from each side before padding.
        padding: Extra margin added around the zone, relative to the zone size.
    """

    top_fraction: float
    horizontal_inset: float
    padding: float


DEFAULT_CAP_ZONE_GEOMETRY = CapZoneGeometry(top_fraction=0.45, horizontal_inset=0.10, padding=0.20)
"""Neutral head/cap zone used when a sport profile does not override the geometry."""

WATER_POLO_CAP_ZONE_GEOMETRY = CapZoneGeometry(
    top_fraction=0.75, horizontal_inset=0.15, padding=0.10
)
"""Head-and-shoulders safe zone: water polo caps sit low in the detector box."""


@dataclass(frozen=True, slots=True)
class WaterMaskSpec:
    """How a Pass 2 window finds its water and when a detection counts as in the water (#204).

    The window mask is a per-pixel majority vote (the median of a binary mask) of an HSV
    water-color test over the window frames, computed on a ``mask_width`` copy. Strongly
    saturated water pixels seed it; weakly saturated ones (glare) join only when connected to a
    seed. Components that are too small, or never reach the lower part of the frame (the sky
    shares the water hue), are dropped. Every kept component is replaced by its convex hull, so
    players, lane ropes and glare inside the pool count as water.

    OpenCV HSV convention: hue 0-179, saturation and value 0-255.

    Attributes:
        hue_min: Lowest water hue.
        hue_max: Highest water hue.
        strong_saturation_min: Saturation of a seed (unmistakable water) pixel.
        weak_saturation_min: Saturation of a glare pixel that may join a seeded component.
        value_min: Darkest water pixel.
        value_max: Brightest water pixel.
        mask_width: Width, in pixels, of the image the mask is computed on.
        vote_share: Share of the window frames a pixel must be water-colored in.
        open_kernel_px: Opening kernel side that removes isolated specks (mask pixels).
        close_kernel_px: Closing kernel side that bridges lane ropes and thin occluders.
        min_component_share: Smallest kept component, as a share of the frame area.
        min_component_bottom: A kept component must reach this share of the frame height.
        min_coverage: Below this water share of the frame the mask is unreliable and unused.
        ball_ring_scale: Width of the ring around a ball box, in box sizes per side.
        ball_min_water_share: Ring water share at or above which a ball is in the water.
        player_band_fraction: Bottom share of a player box that must stand in the water.
        player_min_water_share: Water share of that band at or above which a player is kept.
    """

    hue_min: int
    hue_max: int
    strong_saturation_min: int
    weak_saturation_min: int
    value_min: int
    value_max: int
    mask_width: int
    vote_share: float
    open_kernel_px: int
    close_kernel_px: int
    min_component_share: float
    min_component_bottom: float
    min_coverage: float
    ball_ring_scale: float
    ball_min_water_share: float
    player_band_fraction: float
    player_min_water_share: float


WATER_POLO_WATER_MASK_SPEC = WaterMaskSpec(
    hue_min=88,
    hue_max=118,
    strong_saturation_min=40,
    weak_saturation_min=12,
    value_min=40,
    value_max=245,
    mask_width=480,
    vote_share=0.5,
    open_kernel_px=3,
    close_kernel_px=9,
    min_component_share=0.02,
    min_component_bottom=0.5,
    min_coverage=0.10,
    ball_ring_scale=1.5,
    ball_min_water_share=0.25,
    player_band_fraction=0.25,
    player_min_water_share=0.25,
)
"""Teal pool water, calibrated on the 57 v4 full-match Pass 2 windows (1080p, outdoor pool).

Pool water is hue ~99-110 at saturation ~50-150; glare in front of a goal drops to saturation
~20, and the sky shares the hue at saturation ~30-60. On v4 every spectator box scored a band
water share of 0.0 while 6342/6346 in-water player boxes scored at least 0.25.
"""


@dataclass(frozen=True, slots=True)
class CapColorVoteSpec:
    """How head-zone pixels are cleaned before the HSV team vote, and how far it overrules labels.

    Introduced by #208. Two kinds of pixel are ignored before the color shares are computed:

    * **Specular glare**: bright and unsaturated, so it would read as a white cap. Glare is a
      highlight, so it is masked only while it covers a minority of the zone: a zone that is
      mostly that bright is an overexposed white cap, not glare.
    * **Water**: pixels close to the color of the water right around the player. The water
      pixels of a ring around the player box are found with the #204 water color test (the
      hue band and weak saturation floor of :class:`WaterMaskSpec`); their median color is the
      local water reference. A local reference follows shade and glare across the pool, which
      no fixed range can: shaded water here has the color of the navy caps of other footage.

    The shares are then measured over the remaining pixels. A detector label that contradicts
    strong HSV evidence is down-weighted, because the detector calls most blue caps white.

    OpenCV HSV convention: hue 0-179, saturation and value 0-255.

    Attributes:
        specular_value_min: Brightest-pixel threshold of glare.
        specular_saturation_max: Glare is at most this saturated.
        specular_max_zone_share: Glare is masked only while it covers at most this share of
            the zone.
        water_ring_scale: Width of the reference ring around the player box, in box sizes per
            side.
        water_ring_min_share: Share of the ring pixels that must pass the water color test for
            a usable reference; below it no pixel is masked as water.
        water_hue_tolerance: Largest hue distance of a water pixel from the reference.
        water_saturation_tolerance: Largest saturation distance of a water pixel.
        water_value_tolerance: Largest value distance of a water pixel.
        min_kept_pixel_share: Smallest share of zone pixels left after masking for a vote.
        strong_hsv_min_votes: Fewest tracked-or-opponent HSV votes of strong HSV evidence.
        strong_hsv_min_share: Share of those votes one team needs for strong HSV evidence.
        contradicting_label_weight: Factor on the label votes for the other team.
    """

    specular_value_min: int
    specular_saturation_max: int
    specular_max_zone_share: float
    water_ring_scale: float
    water_ring_min_share: float
    water_hue_tolerance: int
    water_saturation_tolerance: int
    water_value_tolerance: int
    min_kept_pixel_share: float
    strong_hsv_min_votes: int
    strong_hsv_min_share: float
    contradicting_label_weight: float


WATER_POLO_CAP_COLOR_VOTE_SPEC = CapColorVoteSpec(
    specular_value_min=230,
    specular_saturation_max=30,
    specular_max_zone_share=0.25,
    water_ring_scale=0.5,
    water_ring_min_share=0.3,
    water_hue_tolerance=8,
    water_saturation_tolerance=40,
    water_value_tolerance=30,
    min_kept_pixel_share=0.15,
    strong_hsv_min_votes=2,
    strong_hsv_min_share=0.75,
    contradicting_label_weight=0.25,
)
"""Checked offline on the Rerun #1 windows (#208), against 97 hand-labelled tracklets.

Of 40 blue-capped tracklets, 17 were classified as the tracked team before and 7 after; 16 and
33 were excluded as opponents. All 57 white-capped tracklets kept their class (55 tracked, 2
opponent). Shaded water (hue ~106, saturation ~45, value ~75) had voted for navy, and bright
ripples (saturation ~30-50, value ~105-130) for white. The result is flat for hue tolerances
of 6-12, saturation tolerances of 40-60, value tolerances of 25-45, ring scales of 0.3-0.8 and
label weights of 0.25-0.35. Clip 1 navy caps (saturation ~56) stay outside the saturation
tolerance of their water (saturation ~105). No head-zone pixel of Rerun #1 is brighter than
value ~180, so the glare thresholds only act on brighter footage.
"""


@dataclass(frozen=True, slots=True)
class BallFilterSpec:
    """World-static suppression and temporal selection of Pass 2 ball candidates (#204).

    Sightings are compared after camera-motion compensation, so a static object stays at one
    world position even while the camera pans. A ball in play never does for long; a ball in
    flight over the deck never repeats a position at all.

    Attributes:
        static_radius_box_sizes: Two sightings are at one world position when their centers are
            at most this many box sizes (the larger box side) apart.
        static_min_frames: Distinct frames at one world position that make a candidate
            world-static clutter (deck cones, trees, lane-rope floats).
        static_min_span_sec: Two sightings at one world position at least this far apart in
            time also make a candidate world-static, for clutter detected only intermittently.
        outside_water_min_frames: Outside the water, this many distinct frames at one world
            position already reject a candidate.
        consistency_floor: Score factor of a candidate out of reach of the previous ball.
        max_ball_speed_diagonals_per_sec: Ball travel per second, in frame diagonals, that is
            still fully consistent with the previous accepted ball.
        consistency_max_gap_sec: A previous accepted ball older than this is ignored.
        outside_water_rank_factor: Score factor of a candidate whose ring is not water (#204
            step 2). It ranks such a candidate below an in-water one of the same frame without
            rejecting it, because a ball in flight is often seen over the deck or the sky.
    """

    static_radius_box_sizes: float
    static_min_frames: int
    static_min_span_sec: float
    outside_water_min_frames: int
    consistency_floor: float
    max_ball_speed_diagonals_per_sec: float
    consistency_max_gap_sec: float
    outside_water_rank_factor: float


DEFAULT_BALL_FILTER_SPEC = BallFilterSpec(
    static_radius_box_sizes=0.25,
    static_min_frames=4,
    static_min_span_sec=2.0,
    outside_water_min_frames=2,
    consistency_floor=0.5,
    max_ball_speed_diagonals_per_sec=1.0,
    consistency_max_gap_sec=1.0,
    outside_water_rank_factor=0.5,
)
"""Calibrated on the v4 ``frameEvidence`` ball samples (4 fps, kept balls only).

A 0.25 box-size radius holds deck-cone jitter (~6 px) and slow pans, but not a ball drifting
~8 px per frame. The thresholds remove the cone and tree samples of v4 events 040, 046, 051,
065 and 067; a ball held still for a second is the known false positive. The outside-water
rank factor is provisional: v4 evidence holds no competing candidates, so it is tuned on the
first rerun with schema v2 evidence (#206).
"""


@dataclass(frozen=True, slots=True)
class Pass2GuardrailSpec:
    """Thresholds of the Pass 2 domain guardrails of #207.

    Attributes:
        same_box_min_iou: Two tracklet boxes on one shared frame show the same player when their
            IoU reaches this value. Every Pass 2 window runs the same detector on the same video
            frames, so one player seen by two windows gives near-identical boxes.
        same_box_min_shared_frames: Fewest frames both tracklets must be observed on before
            their boxes can identify one player: one second at the 4 fps Pass 2 sampling.
        same_box_min_match_share: Share of the shared frames whose boxes must match.
        shared_frame_tolerance_sec: Two observations at most this far apart in time are on the
            same video frame (half the 4 fps sampling step leaves room for rounding only).
        shot_flight_min_segments: Consecutive linked ball segments in one horizontal direction
            that make a sustained flight. A single fast segment is often a detection jumping
            between objects, so it never decides the direction of a shot alone.
        shot_flight_min_speed: Ball speed, in frame diagonals per second, of every segment of a
            flight (the release speed of the time anchoring).
        shot_away_min_speed: Horizontal speed away from the target goal, in frame diagonals per
            second, at which a shot's flight contradicts the match orientation.
    """

    same_box_min_iou: float
    same_box_min_shared_frames: int
    same_box_min_match_share: float
    shared_frame_tolerance_sec: float
    shot_flight_min_segments: int
    shot_flight_min_speed: float
    shot_away_min_speed: float


DEFAULT_PASS2_GUARDRAIL_SPEC = Pass2GuardrailSpec(
    same_box_min_iou=0.5,
    same_box_min_shared_frames=4,
    same_box_min_match_share=0.5,
    shared_frame_tolerance_sec=0.05,
    shot_flight_min_segments=2,
    shot_flight_min_speed=0.25,
    shot_away_min_speed=0.15,
)
"""Checked offline on the v4 and Rerun #1 evidence (#207).

On Rerun #1 the assists of events 023, 039 and 074 match the labelled scorer track of their
goals on all 17, 19 and 9 shared frames at IoU 1.0; a co-observation shorter than a second (3
frames) is not trusted. The ``SHOT_DIRECTION_INCONSISTENT`` flight of event 012 moves away from
the attacked goal at 0.28 diagonals per second, while no flight of a labelled real shot does.
"""

_SIDE_LEFT: Literal["left"] = "left"
_SIDE_RIGHT: Literal["right"] = "right"

ExpectedGoal = Literal["attacked", "defended"]
"""Goal of the tracked team an event is expected at: the one it attacks or the one it defends."""


@dataclass(frozen=True, slots=True)
class GoalSideRule:
    """Where an event must happen relative to the tracked team's goals.

    Attributes:
        expected_goal: The tracked-team goal the event belongs to.
        counterpart: Event definition that replaces the event when it is observed at the other
            goal, or ``None`` when such an observation cannot be a tracked-team event at all
            (the event is dropped).
    """

    expected_goal: ExpectedGoal
    counterpart: EventDefinitionId | None


@dataclass(frozen=True, slots=True)
class LeadToGoalWindow:
    """How far before a goal a cause event may be linked to it as ``isLeadToGoal``.

    Attributes:
        cause_class: Short label of the cause class, e.g. ``live_play``.
        max_active_sec: Largest active play time (stoppages excluded) from cause to goal.
        stoppage_allowed: Whether a stoppage between the cause and the goal keeps the link.
    """

    cause_class: str
    max_active_sec: float
    stoppage_allowed: bool


@dataclass(frozen=True, slots=True)
class ClipWindow:
    """Seconds of video the verifier sees before and after a candidate's claimed moment."""

    pre_sec: float
    post_sec: float


DEFAULT_EVENT_CLIP_WINDOW = ClipWindow(_DEFAULT_EVENT_PRE_SEC, _DEFAULT_EVENT_POST_SEC)
DEFAULT_ANCHOR_CLIP_WINDOW = ClipWindow(_DEFAULT_ANCHOR_PRE_SEC, _DEFAULT_ANCHOR_POST_SEC)


def _clip_length(window: ClipWindow) -> float:
    return window.pre_sec + window.post_sec


@dataclass(frozen=True, slots=True)
class Pass2Window:
    """Seconds of 4K video Pass 2 inspects before and after an event's Pass 1 time (#205).

    The same span bounds the ball-release search of the event-time anchoring.
    """

    before_sec: float
    after_sec: float

    @classmethod
    def symmetric(cls, half_sec: float) -> Pass2Window:
        """The window ``[t - half_sec, t + half_sec]``."""
        return cls(half_sec, half_sec)

    @property
    def span_sec(self) -> float:
        """Length of the window in seconds."""
        return self.before_sec + self.after_sec

    @property
    def center_offset_sec(self) -> float:
        """Offset of the window centre from the Pass 1 time (negative: centred earlier)."""
        return (self.after_sec - self.before_sec) / 2.0

    def to_dict(self) -> dict[str, float]:
        """JSON-serializable form, as persisted in the ``frameEvidence`` block."""
        return {"beforeSec": float(self.before_sec), "afterSec": float(self.after_sec)}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> Pass2Window:
        """Parse the form written by :meth:`to_dict`."""
        return cls(float(payload["beforeSec"]), float(payload["afterSec"]))


@dataclass(frozen=True, slots=True)
class GoalStoppageRules:
    """How a goal is tied to its own stoppage for the goal-stoppage cross-check (#181).

    Attributes:
        pre_sec: Seconds before the goal a ``StoppageStart`` may sit and still be its whistle.
        post_sec: Seconds after the goal its ``StoppageStart`` may sit.
        drop_confidence: Smallest verifier confidence of the stoppage rejection that drops the
            goal; a weaker rejection only sends it to review.
        min_goal_stoppage_sec: A goal backed only by shorter stoppages is dropped after the
            anchor refinement (#236); ``0.0`` disables the rule.
        suspect_goal_stoppage_sec: A goal backed only by stoppages shorter than this, but not
            below the minimum, is sent to review (#236); ``0.0`` disables the rule.
    """

    pre_sec: float
    post_sec: float
    drop_confidence: float
    min_goal_stoppage_sec: float = 0.0
    suspect_goal_stoppage_sec: float = 0.0


@dataclass(frozen=True, slots=True)
class DuplicatePairRule:
    """Two different definitions that can be the same action detected twice (#203).

    Attributes:
        definitions: System event definition ids that can stand for one action; any two different
            ids of the set are such a pair.
        window_sec: Largest time difference at which the pair is one action.
        same_conflict_group_only: Collapse the pair only when both events belong to the same
            Pass 1 label-conflict group (the same moment re-detected in overlapping chunks).
    """

    definitions: frozenset[EventDefinitionId]
    window_sec: float
    same_conflict_group_only: bool = False


@dataclass(frozen=True, slots=True)
class DuplicateSuppressionRules:
    """Which verified events are near-duplicates of each other (#203).

    Attributes:
        same_definition_window_sec: Largest time difference at which two events of the same
            definition are one action.
        pair_rules: Cross-definition pairs that may collapse; every other pair of different
            definitions is never merged.
    """

    same_definition_window_sec: float
    pair_rules: tuple[DuplicatePairRule, ...] = ()

    @property
    def longest_window_sec(self) -> float:
        """The largest window of any rule."""
        return max(
            [self.same_definition_window_sec, *(rule.window_sec for rule in self.pair_rules)]
        )

    def window_sec(
        self,
        first: EventDefinitionId,
        second: EventDefinitionId,
        *,
        same_conflict_group: bool,
    ) -> float | None:
        """Window within which ``first`` and ``second`` collapse, or ``None`` when they never do."""
        if first == second:
            return self.same_definition_window_sec
        pair = frozenset({first, second})
        rule = next((item for item in self.pair_rules if pair <= item.definitions), None)
        if rule is None or (rule.same_conflict_group_only and not same_conflict_group):
            return None
        return rule.window_sec


LIVE_PLAY_CAUSE: str = "live_play"
DISCIPLINARY_CAUSE: str = "disciplinary"


@dataclass(frozen=True, slots=True)
class PromptRuleBlock:
    """A titled group of sport-specific rules rendered into the Pass 1 prompt."""

    title: str
    rules: tuple[str, ...]

    def format(self) -> str:
        """Render the block as a markdown section for a prompt."""
        return f"### {self.title}\n" + "\n".join(f"- {rule}" for rule in self.rules)


@dataclass(frozen=True, slots=True)
class Pass1PromptText:
    """Sport-specific wording fragments consumed by the Pass 1 prompt builder."""

    conceded_events_clause: str
    active_players_label: str
    audio_cues: str
    period_start_cue: str
    period_end_cue: str
    stoppage_start_cue: str
    stoppage_end_cue: str


class StoppageReason(StrEnum):
    """Why a referee whistle sounded, as reported for a ``StoppageStart`` anchor (#211).

    Clock-stopping and non-clock-stopping whistle types share one enum, so a model can classify
    any whistle explicitly instead of guessing; the sport's :class:`StoppageClockRule` decides
    which reasons stop the clock.
    """

    GOAL = "goal"
    TIMEOUT = "timeout"
    PENALTY = "penalty"
    TECHNICAL = "technical"
    PERIOD_END = "period_end"
    EXCLUSION = "exclusion"
    FREE_THROW = "free_throw"
    CORNER_THROW = "corner_throw"
    GOAL_THROW = "goal_throw"
    OTHER_WHISTLE = "other_whistle"


STOPPAGE_REASON_NOT_CLOCK_STOPPING: str = "STOPPAGE_REASON_NOT_CLOCK_STOPPING"
"""Diagnostic of a ``StoppageStart`` removed because its reason never stops the clock (#211)."""


class GoalCue(StrEnum):
    """Post-goal cue the verifier observed in a goal clip (#212).

    A real goal stops play; the cues seen in the seconds after it confirm the goal, while
    ``PLAY_CONTINUES`` contradicts it (rebound contest, save and outlet, counterattack, or a
    post/crossbar rebound staying in play).
    """

    BALL_IN_NET = "BALL_IN_NET"
    REFEREE_GOAL_SIGNAL = "REFEREE_GOAL_SIGNAL"
    GK_RETRIEVES_TO_CENTRE = "GK_RETRIEVES_TO_CENTRE"
    TEAMS_RETURN_TO_HALVES = "TEAMS_RETURN_TO_HALVES"
    PERIOD_END = "PERIOD_END"
    PLAY_CONTINUES = "PLAY_CONTINUES"


_STRONG_GOAL_CUES: frozenset[GoalCue] = frozenset(
    {GoalCue.BALL_IN_NET, GoalCue.REFEREE_GOAL_SIGNAL}
)
"""Cues that confirm a goal on their own."""

_SUPPORTING_GOAL_CUES: frozenset[GoalCue] = frozenset(
    {GoalCue.GK_RETRIEVES_TO_CENTRE, GoalCue.TEAMS_RETURN_TO_HALVES, GoalCue.PERIOD_END}
)
"""Cues that confirm a goal only together with another supporting cue."""

_MIN_SUPPORTING_GOAL_CUES: int = 2


def goal_cues_confirm_goal(cues: Sequence[GoalCue]) -> bool:
    """Return True when the post-goal cues confirm a goal (#212).

    ``PLAY_CONTINUES`` always contradicts the goal. Otherwise ``BALL_IN_NET`` or
    ``REFEREE_GOAL_SIGNAL`` confirms it on its own, and the supporting cues
    (``GK_RETRIEVES_TO_CENTRE``, ``TEAMS_RETURN_TO_HALVES``, ``PERIOD_END``) confirm it when at
    least two distinct ones are present. ``PERIOD_END`` alone (a miss at the buzzer) does not.

    Args:
        cues: The cues the verifier reported for one goal clip.

    Returns:
        Whether the goal is confirmed.
    """
    present = frozenset(cues)
    if GoalCue.PLAY_CONTINUES in present:
        return False
    if present & _STRONG_GOAL_CUES:
        return True
    return len(present & _SUPPORTING_GOAL_CUES) >= _MIN_SUPPORTING_GOAL_CUES


_STOPPAGE_RULE_TITLE = "Stoppage Clock Rule"
_RESTART_RULE_TITLE = "Restart Whistle (`StoppageEnd`)"
_PENALTY_TIMEOUT_RULE_TITLE = "Penalty And Timeout Cues"


def _reason_codes(reasons: frozenset[StoppageReason]) -> str:
    """The reasons as backticked codes, in enum declaration order."""
    return ", ".join(f"`{reason.value}`" for reason in StoppageReason if reason in reasons)


@dataclass(frozen=True, slots=True)
class StoppageClockRule:
    """Which referee whistles stop the game clock, and the cues that tell them apart (#211).

    Keyed by sport profile, never by event names. Every text field is generic domain wording:
    no match timestamp or match-specific example may appear in it, because it is rendered
    verbatim into the Pass 1 and verifier prompts.

    Attributes:
        clock_stopping_reasons: Reasons whose whistle stops the clock (a ``StoppageStart``).
        excluded_reasons: Whistle types that never stop the clock.
        reason_cues: Short description of every reason, as ``(reason, description)`` pairs.
        restart_cues: How to tell the real restart whistle from intermediate whistles.
        penalty_cues: What a penalty award looks and sounds like.
        timeout_cues: What a team timeout looks and sounds like.
    """

    clock_stopping_reasons: frozenset[StoppageReason]
    excluded_reasons: frozenset[StoppageReason]
    reason_cues: tuple[tuple[StoppageReason, str], ...] = ()
    restart_cues: tuple[str, ...] = ()
    penalty_cues: tuple[str, ...] = ()
    timeout_cues: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        overlap = self.clock_stopping_reasons & self.excluded_reasons
        if overlap:
            raise ValueError(
                f"Reasons both stop and never stop the clock: {_reason_codes(overlap)}"
            )

    def stops_clock(self, reason: StoppageReason) -> bool:
        """Return True when a whistle for ``reason`` stops the game clock."""
        return reason in self.clock_stopping_reasons

    def pass1_blocks(self) -> tuple[PromptRuleBlock, ...]:
        """Rule blocks rendered into the Pass 1 prompt."""
        return (
            PromptRuleBlock(
                title=_STOPPAGE_RULE_TITLE,
                rules=(
                    "The game clock stops ONLY on a referee whistle for one of these reasons: "
                    f"{self._reason_list(self.clock_stopping_reasons)}. Report a "
                    "`StoppageStart` ONLY on such a whistle.",
                    "These whistles NEVER stop the clock, even when a whistle sounds: "
                    f"{self._reason_list(self.excluded_reasons)}. Never report a "
                    "`StoppageStart` / `StoppageEnd` pair for them: play continues.",
                    "Set `stoppage_reason` on EVERY `StoppageStart` to the reason of its "
                    f"whistle: {_reason_codes(self.clock_stopping_reasons)}. When a whistle you "
                    "considered does not stop the clock, classify it explicitly as "
                    f"{_reason_codes(self.excluded_reasons)} instead of guessing a "
                    "clock-stopping reason. Set `stoppage_reason` to null for `PeriodStart`, "
                    "`PeriodEnd` and `StoppageEnd`.",
                ),
            ),
            self._restart_block(()),
            self._penalty_timeout_block(),
        )

    def verifier_blocks(self) -> tuple[PromptRuleBlock, ...]:
        """Rule blocks rendered into the verifier prompt."""
        all_reasons = self.clock_stopping_reasons | self.excluded_reasons
        return (
            PromptRuleBlock(
                title=_STOPPAGE_RULE_TITLE,
                rules=(
                    "The game clock stops ONLY on a referee whistle for one of these reasons: "
                    f"{self._reason_list(self.clock_stopping_reasons)}.",
                    "These whistles NEVER stop the clock, even when a whistle sounds: "
                    f"{self._reason_list(self.excluded_reasons)}.",
                    "For every `StoppageStart` clip set `stoppage_reason` to what the whistle "
                    f"at the claimed moment really was: one of {_reason_codes(all_reasons)}. "
                    "Set `stoppage_reason` to null for event clips and for every other anchor "
                    "type.",
                    "`keep` a `StoppageStart` only when its whistle stops the clock. A whistle "
                    "that never stops the clock is not a stoppage: answer `drop` and still "
                    "report its `stoppage_reason`.",
                    "`StoppageStart` clips run on for several seconds after the whistle. Play "
                    "that goes on immediately, without the players resetting, marks a whistle "
                    "that never stops the clock (one of "
                    f"{_reason_codes(self.excluded_reasons)}). A whistle for a clock-stopping "
                    f"reason ({_reason_codes(self.clock_stopping_reasons)}) is still kept even "
                    "when play resumes after only a brief delay, for example a short "
                    f"`{StoppageReason.TECHNICAL.value}` delay such as a lost cap.",
                ),
            ),
            self._restart_block(
                (
                    "When the claimed `StoppageEnd` sits on such an earlier intermediate "
                    "whistle and the real restart whistle comes later in the clip, answer "
                    "`retime` with the offset of the real restart instead of `keep` or `drop`.",
                )
            ),
            self._penalty_timeout_block(),
        )

    def _description(self, reason: StoppageReason) -> str:
        return next((text for item, text in self.reason_cues if item == reason), reason.value)

    def _reason_list(self, reasons: frozenset[StoppageReason]) -> str:
        return "; ".join(
            f"`{reason.value}` ({self._description(reason)})"
            for reason in StoppageReason
            if reason in reasons
        )

    def _restart_block(self, extra_rules: tuple[str, ...]) -> PromptRuleBlock:
        return PromptRuleBlock(title=_RESTART_RULE_TITLE, rules=(*self.restart_cues, *extra_rules))

    def _penalty_timeout_block(self) -> PromptRuleBlock:
        rules = [
            f"{label} cues: " + "; ".join(cues) + "."
            for label, cues in (
                ("Penalty award", self.penalty_cues),
                ("Timeout", self.timeout_cues),
            )
            if cues
        ]
        penalty, timeout = StoppageReason.PENALTY, StoppageReason.TIMEOUT
        if self.stops_clock(penalty) and self.stops_clock(timeout):
            rules.append(
                "A penalty award and a timeout of either team both stop the clock: report each "
                f"as a `StoppageStart` (`stoppage_reason` `{penalty.value}` or "
                f"`{timeout.value}`), even when no goal is scored around it."
            )
        return PromptRuleBlock(title=_PENALTY_TIMEOUT_RULE_TITLE, rules=tuple(rules))


class SportProfile(ABC):
    """Sport-specific behavior consumed by an otherwise sport-agnostic pipeline."""

    @property
    @abstractmethod
    def key(self) -> str:
        """Stable profile identifier, e.g. ``water_polo``."""

    @property
    @abstractmethod
    def pass1_text(self) -> Pass1PromptText:
        """Wording fragments for the Pass 1 prompt."""

    @property
    def goalkeeper_label_token(self) -> str | None:
        """Lower-case detector class substring that marks a goalkeeper, if the sport has one."""
        return None

    @property
    def goalkeeper_cap_color(self) -> str | None:
        """Cap color worn by goalkeepers regardless of team, if the sport mandates one."""
        return None

    @property
    def sport_id(self) -> SportId | None:
        """System ``sportId`` served by this profile (``None`` for the neutral profile)."""
        return None

    @property
    def system_event_definition_ids(self) -> frozenset[EventDefinitionId]:
        """Allowlist of the system event definitions this profile accepts on intake."""
        return frozenset()

    @property
    def goalkeeper_position_ids(self) -> frozenset[PositionId]:
        """``positionId`` values of the goalkeeper position."""
        return frozenset()

    @property
    def goalkeeper_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events normally performed by the goalkeeper."""
        return frozenset()

    @property
    def field_only_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events a goalkeeper can never perform.

        Only structurally impossible goalkeeper actions belong here. Rare-but-legal goalkeeper
        actions (passes, assists, turnovers, fouls) must stay out of this set, otherwise the
        review-only role gate raises false flags.
        """
        return frozenset()

    @property
    def strict_goalkeeper_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events that only the goalkeeper performs, attributed from the lineup role.

        A subset of :attr:`goalkeeper_event_ids`. These events skip spatial actor matching and
        cap OCR (#180); the rare field-player case (a goal-line save) is ignored.
        """
        return frozenset()

    @property
    def goalkeeper_exclusion_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events that remove their actor from play (exclusions and red cards)."""
        return frozenset()

    @property
    def disqualifying_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events whose actor never returns to the match, whatever ``foulImpact`` says."""
        return frozenset()

    @property
    def reviewer_only_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events that only a reviewer chooses.

        They are neither offered to the vision model nor accepted from it.
        """
        return frozenset()

    @property
    def ball_action_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of possession events whose actor holds or releases the ball (#183).

        Together with shot-class definitions, these are the events whose Pass 2 time may be
        refined from ball motion when refined actor matching is enabled.
        """
        return frozenset()

    @property
    def non_possession_actor_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of field events whose actor neither holds nor wins the ball (#235).

        The ball cannot single out the actor of such an event among nearby teammates, so a
        confident cap reading may still belong to the wrong player. These events never
        auto-confirm. The set is disjoint from :attr:`ball_action_event_ids`, which also drives
        the Pass 2 event-time refinement and must not be extended for this purpose.
        """
        return frozenset()

    @property
    def scorer_distinct_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of goal causes whose actor is never the scorer of the goal they lead to (#207).

        When such a cause and its linked goal resolve to the same player, Pass 2 falls back to
        the cause's runner-up tracklet and keeps the cause in review.
        """
        return frozenset()

    @property
    def shot_event_ids(self) -> frozenset[EventDefinitionId]:
        """Shot-class definitions (``isShot`` in the system catalog), independent of any draft."""
        return frozenset()

    @property
    def shot_action_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events in which a player shoots the ball but the seed has no ``isShot`` (#265).

        Pass 2 treats them like the ``isShot`` definitions in three places: the actor-review gate
        that keeps every shot in review, the ball-release time refinement and the shot weights of
        the actor matching. Everything else, including the draft's ``isShot`` flag, keeps following
        the seed.
        """
        return frozenset()

    @property
    def shot_stop_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of the ``isShot`` events whose player stops the ball instead of shooting it (#285).

        The seed flags them ``isShot`` so that TTA keeps their place on the shot map. Their player
        never releases the ball, so nothing that Pass 2 does for a shooter applies to them.
        """
        return frozenset()

    @property
    def pass2_guardrails(self) -> Pass2GuardrailSpec:
        """Thresholds of the Pass 2 domain guardrails (#207)."""
        return DEFAULT_PASS2_GUARDRAIL_SPEC

    @property
    def goalkeeper_exclusion_lookback_sec(self) -> float:
        """Active play time after an exclusion of the goalkeeper during which it is not credited.

        Only the default for snapshots that do not tell the duration of an exclusion; callers use
        :func:`resolve_exclusion_duration_sec`.
        """
        return 0.0

    @property
    def conceded_event_ids(self) -> frozenset[EventDefinitionId]:
        """Ids of events attributed to the tracked team although the opponent acts first."""
        return frozenset()

    @property
    def polarity_example_ids(self) -> tuple[EventDefinitionId, EventDefinitionId] | None:
        """``(positive, negative)`` pair quoted in the Pass 1 prompt as a polarity example."""
        return None

    @property
    def pass1_rules(self) -> tuple[PromptRuleBlock, ...]:
        """Sport-specific rule blocks appended to the Pass 1 prompt."""
        return ()

    @property
    def verifier_rules(self) -> tuple[PromptRuleBlock, ...]:
        """Sport-specific rule blocks appended to the verifier prompt."""
        return ()

    @property
    def verifier_confusable_sets(self) -> tuple[frozenset[EventDefinitionId], ...]:
        """Groups of event definition ids the verifier may relabel between."""
        return ()

    @property
    def verifier_one_way_relabels(
        self,
    ) -> Mapping[EventDefinitionId, frozenset[EventDefinitionId]]:
        """Extra relabel targets allowed in one direction only (#212).

        Keyed by the source definition; the reverse relabel stays forbidden unless a symmetric
        confusable set also allows it.
        """
        return {}

    @property
    def stoppage_clock_rule(self) -> StoppageClockRule | None:
        """Which whistles stop the game clock (#211); ``None`` disables the rule and its filter."""
        return None

    @property
    def pass2_crop_subject(self) -> str:
        """Description of the cropped subject used by the Pass 2 cap-number prompt."""
        return "cropped player head/cap frames"

    @property
    def pass2_occlusion_hint(self) -> str:
        """Typical visual obstruction that hides a cap number in Pass 2 crops."""
        return "blur, occlusion, or a bad viewing angle"

    @property
    def cap_zone_geometry(self) -> CapZoneGeometry:
        """Head/cap zone geometry used for crops, team-color sampling and ambiguity checks."""
        return DEFAULT_CAP_ZONE_GEOMETRY

    @property
    def max_balls_per_frame(self) -> int:
        """Most ball detections kept per frame (highest confidence first).

        A match has one ball in play, so extra detections are false positives such as deck
        cones or fence artifacts.
        """
        return 1

    @property
    def water_mask_spec(self) -> WaterMaskSpec | None:
        """Water region of a Pass 2 window (#204); ``None`` for sports not played in water."""
        return None

    @property
    def cap_color_vote_spec(self) -> CapColorVoteSpec | None:
        """Pixel masking and label down-weighting of the HSV team vote (#208).

        ``None`` keeps the plain vote: no pixel is masked and labels keep their weight.
        """
        return None

    @property
    def ball_filter_spec(self) -> BallFilterSpec:
        """World-static suppression and temporal selection of Pass 2 balls (#204)."""
        return DEFAULT_BALL_FILTER_SPEC

    @property
    def period_start_lead_sec(self) -> float:
        """Seconds before an observed ``PeriodStart`` that still belong to that period.

        Covers actions that legitimately precede the anchored period start, such as a
        swim-off contested between the start whistle and the first ball touch.
        """
        return 0.0

    @property
    def first_touch_event_ids(self) -> frozenset[EventDefinitionId]:
        """Events that mark the first ball touch after a period-start whistle (none: disabled)."""
        return frozenset()

    @property
    def first_touch_window_sec(self) -> float:
        """Seconds after a ``PeriodStart`` whistle searched for a first-touch event."""
        return 0.0

    @property
    def first_touch_offset_sec(self) -> float:
        """Estimated delay from the whistle to the first ball touch when no event marks it."""
        return 0.0

    @property
    def min_stoppage_sec(self) -> float:
        """Stoppage pairs shorter than this are implausible and dropped (0 disables)."""
        return 0.0

    @property
    def suspect_stoppage_sec(self) -> float:
        """Stoppage pairs shorter than this have a possibly early end and are flagged."""
        return 0.0

    @property
    def inferred_stoppage_sec(self) -> float:
        """Duration given to a stoppage whose end was dropped (0 prunes such a start instead)."""
        return 0.0

    @property
    def live_play_contradiction_confidence(self) -> float:
        """Minimum confidence of a live-play verdict at a dropped ``StoppageEnd`` that removes
        its orphaned ``StoppageStart`` instead of inferring an end (0 disables the rule)."""
        return 0.0

    def break_after_period_sec(self, period_number: int, periods_count: int) -> float:
        """Nominal break in seconds that follows ``period_number`` of ``periods_count``.

        Only bounds how far an inferred period boundary may sit from its neighbouring period.
        """
        return _DEFAULT_PERIOD_BREAK_SEC

    @property
    def ends_swap_after_period(self) -> int | None:
        """Last period before the teams change ends, or ``None`` when ends never change.

        Periods up to and including this number share the period-1 orientation; every later
        period uses the opposite one.
        """
        return None

    @property
    def goal_side_rules(self) -> Mapping[EventDefinitionId, GoalSideRule]:
        """Side-dependent events and the goal each must happen at (see :class:`GoalSideRule`)."""
        return {}

    @property
    def orientation_twin_pairs(self) -> tuple[tuple[EventDefinitionId, EventDefinitionId], ...]:
        """Opposite-polarity pairs that cannot both happen at the same moment (goal twins)."""
        return ()

    @property
    def goal_event_ids(self) -> frozenset[EventDefinitionId]:
        """Goal-role definitions (scored and conceded); never flagged ``isLeadToGoal``."""
        return frozenset()

    def verifier_event_window(self, event_definition_id: EventDefinitionId) -> ClipWindow:
        """Verifier clip window of an event definition."""
        return DEFAULT_EVENT_CLIP_WINDOW

    @property
    def verifier_event_windows(self) -> Mapping[EventDefinitionId, ClipWindow]:
        """Event definitions with a window other than the default (empty: all default)."""
        return {}

    def longest_verifier_event_window(self) -> tuple[EventDefinitionId | None, ClipWindow]:
        """The longest event clip window of the profile and a definition that uses it.

        ``None`` as the definition means the default window is the longest.
        """
        longest: tuple[EventDefinitionId | None, ClipWindow] = (None, DEFAULT_EVENT_CLIP_WINDOW)
        for definition_id, window in self.verifier_event_windows.items():
            if _clip_length(window) > _clip_length(longest[1]):
                longest = (definition_id, window)
        return longest

    def verifier_anchor_window(self, anchor_type: TimeAnchorType) -> ClipWindow:
        """Verifier clip window of a time anchor type."""
        return DEFAULT_ANCHOR_CLIP_WINDOW

    @property
    def pass2_event_windows(self) -> Mapping[EventDefinitionId, Pass2Window]:
        """Event definitions with a Pass 2 role window (#205); the others use the default."""
        return {}

    def pass2_window(
        self, event_definition_id: EventDefinitionId, default: Pass2Window
    ) -> Pass2Window:
        """Pass 2 window of an event definition: its role window, else ``default``.

        Args:
            event_definition_id: Definition of the Pass 1 event.
            default: The job's symmetric window (``pass2WindowHalfSec``).
        """
        return self.pass2_event_windows.get(event_definition_id, default)

    @property
    def verifier_retime_anchor_types(self) -> frozenset[TimeAnchorType]:
        """Anchor types the verifier may move forward in time (``retime`` verdict)."""
        return frozenset({TimeAnchorType.STOPPAGE_END, TimeAnchorType.PERIOD_START})

    @property
    def verifier_max_retime_sec(self) -> float:
        """Largest forward offset of a ``retime`` verdict."""
        return _DEFAULT_MAX_RETIME_SEC

    @property
    def goal_stoppage_rules(self) -> GoalStoppageRules | None:
        """Goal-stoppage cross-check rules, or ``None`` to disable the cross-check."""
        return None

    @property
    def goal_backtrack_window(self) -> ClipWindow | None:
        """Clip around each verified goal asking which action caused it (``None``: disabled)."""
        return None

    def goal_cause_guidance(self, event_definition_id: EventDefinitionId) -> str | None:
        """Visual criteria the goal back-tracking prompt gives for one cause (#213).

        Args:
            event_definition_id: An eligible goal cause.

        Returns:
            The criteria, or ``None`` when the profile has none for that definition.
        """
        return None

    @property
    def duplicate_suppression_rules(self) -> DuplicateSuppressionRules | None:
        """Post-verification near-duplicate suppression rules (``None``: disabled, #203)."""
        return None

    def event_polarity(self, event_definition_id: EventDefinitionId) -> bool | None:
        """``isPositive`` of a system definition, or ``None`` when the profile does not know it."""
        return None

    @property
    def lead_to_goal_windows(self) -> Mapping[EventDefinitionId, LeadToGoalWindow]:
        """Definitions that can cause a goal, with their link window (empty: no linking).

        A scored goal links only to a positive definition and a conceded goal only to a
        negative one, so the polarity of each definition decides which goals it can cause.
        """
        return {}

    def goalkeeper_side_violation(
        self,
        event_definition_id: EventDefinitionId,
        tracked_attack_direction: str | None,
        pool_zone_hint: str | None,
    ) -> bool:
        """Return True when a goalkeeper event occurs on the wrong side for the tracked team.

        Review-only hook: callers block auto-confirmation, they never reassign the actor.
        The neutral implementation never reports a violation.
        """
        return False

    def is_goalkeeper(self, position_id: PositionId) -> bool:
        """Return True when ``position_id`` is the goalkeeper position."""
        return position_id in self.goalkeeper_position_ids

    def is_goalkeeper_entry(self, entry: LineupEntry) -> bool:
        """Return True when a player of a lineup is a goalkeeper.

        The database decides. The positions known to the profile only count for a snapshot that
        does not carry the flag yet.
        """
        if entry.is_goalkeeper is not None:
            return entry.is_goalkeeper
        return self.is_goalkeeper(entry.position_id)

    def is_goalkeeper_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True when the event is normally performed by the goalkeeper."""
        return event_definition_id in self.goalkeeper_event_ids

    def is_strict_goalkeeper_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True when the event is attributed from the goalkeeper role (#180)."""
        return event_definition_id in self.strict_goalkeeper_event_ids

    def is_ball_action_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True for a possession event whose actor holds or releases the ball."""
        return event_definition_id in self.ball_action_event_ids

    def is_non_possession_actor_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True for a field event whose actor neither holds nor wins the ball (#235)."""
        return event_definition_id in self.non_possession_actor_event_ids

    def is_shot_action_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True for a shot that the seed does not flag ``isShot`` (#265)."""
        return event_definition_id in self.shot_action_event_ids

    def is_shot_stop_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True for an ``isShot`` event whose player stops the shot (#285)."""
        return event_definition_id in self.shot_stop_event_ids

    def follows_ball_release(self, definition: EventDefinition) -> bool:
        """Return True when the event is timed and weighted by the ball release of a shooter."""
        event_id = definition.event_definition_id
        is_shot = definition.is_shot or self.is_shot_action_event(event_id)
        return is_shot and not self.is_shot_stop_event(event_id)

    def is_field_only_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True when the event can never be performed by a goalkeeper."""
        return event_definition_id in self.field_only_event_ids

    def is_conceded_event(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True for events credited to the tracked team although the opponent acts."""
        return event_definition_id in self.conceded_event_ids

    def are_confusable(self, first: EventDefinitionId, second: EventDefinitionId) -> bool:
        """Return True when the verifier may relabel ``first`` as ``second`` (or vice versa)."""
        if first == second:
            return False
        return any(first in group and second in group for group in self.verifier_confusable_sets)

    def can_relabel(self, source: EventDefinitionId, target: EventDefinitionId) -> bool:
        """Return True when the verifier may relabel ``source`` as ``target``.

        Allowed for a symmetric confusable pair (:meth:`are_confusable`) or a one-way target of
        ``source`` (:attr:`verifier_one_way_relabels`).
        """
        if self.are_confusable(source, target):
            return True
        return source != target and target in self.verifier_one_way_relabels.get(
            source, frozenset()
        )

    def relabel_changes_actor(
        self, previous: EventDefinitionId, relabeled: EventDefinitionId
    ) -> bool:
        """Return True when relabeling ``previous`` as ``relabeled`` implies a different actor.

        The acting player changes when the goalkeeper-event status differs (for example
        ``Steal`` <-> ``Save``) or when the conceded-event status differs, i.e. the acting team
        flips with the goal polarity (``Goal`` POSITIVE <-> ``Goal`` NEGATIVE). It also changes
        between goal-side counterparts, which are the two teams' sides of one action (the blocker
        of a ``Field Block`` <-> the shooter of a ``Shot Blocked``). Same-actor relabels such as
        ``Shot on Goal`` <-> ``Missed Shot`` return False.
        """
        return (
            self.is_goalkeeper_event(previous) != self.is_goalkeeper_event(relabeled)
            or self.is_conceded_event(previous) != self.is_conceded_event(relabeled)
            or self._is_goal_side_counterpart(previous, relabeled)
        )

    def _is_goal_side_counterpart(
        self, previous: EventDefinitionId, relabeled: EventDefinitionId
    ) -> bool:
        rule = self.goal_side_rules.get(previous)
        return rule is not None and rule.counterpart == relabeled

    def expected_actor_cap_color(
        self, event_definition_id: EventDefinitionId, tracked_hint: str | None
    ) -> str | None:
        """Cap color the acting player of the event is expected to wear.

        Goalkeeper-only events use the sport's goalkeeper cap color; every other event falls
        back to the tracked team's cap color hint.
        """
        if self.goalkeeper_cap_color and self.is_goalkeeper_event(event_definition_id):
            return self.goalkeeper_cap_color
        return tracked_hint

    def build_event_catalog(
        self, definitions: Sequence[EventDefinitionSnapshot]
    ) -> list[EventDefinition]:
        """Build the internal event catalog with deterministic prompt codes."""
        return build_event_catalog(definitions)


class DefaultProfile(SportProfile):
    """Neutral profile without sport-specific roles.

    It is never resolved from a snapshot (unknown sports are rejected on intake); callers and
    tests pass it explicitly to run the pipeline without any role rules.
    """

    _TEXT = Pass1PromptText(
        conceded_events_clause="(plus negative events conceded by the tracked team) ",
        active_players_label="Active players per team on the field",
        audio_cues="(referee whistles, period horn/buzzer)",
        period_start_cue="period start whistle",
        period_end_cue="end-of-period buzzer/horn",
        stoppage_start_cue="timeout/score/review pause",
        stoppage_end_cue="play restart whistle",
    )

    @property
    def key(self) -> str:
        return "default"

    @property
    def pass1_text(self) -> Pass1PromptText:
        return self._TEXT


class WaterPoloProfile(SportProfile):
    """Water polo conventions preserved verbatim from the pre-profile baseline."""

    _GOALKEEPER_POSITION_IDS: frozenset[PositionId] = frozenset({wp.GOALKEEPER_POSITION_ID})
    _GOALKEEPER_CAP_COLOR = "red"
    _GOALKEEPER_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {wp.GOAL_CONCEDED, wp.SAVE, wp.GOALKEEPER_ERROR}
    )
    # Goalkeeper Error keeps the spatial matcher: it is not attributed from the role (#180).
    _STRICT_GOALKEEPER_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {wp.GOAL_CONCEDED, wp.SAVE}
    )
    _GOALKEEPER_EXCLUSION_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {wp.EXCLUSION, wp.RED_CARD}
    )
    _DISQUALIFYING_EVENT_IDS: frozenset[EventDefinitionId] = frozenset({wp.RED_CARD})
    _CONCEDED_EVENT_IDS: frozenset[EventDefinitionId] = frozenset({wp.GOAL_CONCEDED})
    # Possession events whose actor holds or releases the ball (#183 event-time refinement).
    _BALL_ACTION_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {wp.GOAL, wp.KEY_PASS, wp.ASSIST, wp.TURNOVER, wp.BAD_PASS}
    )
    # Field events whose actor neither holds nor wins the ball (#235): the beaten sprinter or
    # defender, the blocker, both sides of a foul and the team-level Timeout, which has no actor in
    # play at all. Sprint Won and Steal stay out because their actor takes the ball. Ball Under is
    # in neither set: its actor holds the ball, but adding it to the ball actions would also move
    # its Pass 2 time to a ball release it does not have.
    _NON_POSSESSION_ACTOR_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {
            wp.SPRINT_LOST,
            wp.PLAYER_BEATEN,
            wp.FIELD_BLOCK,
            wp.EXCLUSION,
            wp.EXCLUSION_EARNED,
            wp.PENALTY_COMMITTED,
            wp.PENALTY_EARNED,
            wp.OFFENSIVE_FOUL,
            wp.RED_CARD,
            wp.TIMEOUT,
        }
    )
    # An assist is a pass to the scorer: its actor is never the scorer of the linked goal (#207).
    _SCORER_DISTINCT_EVENT_IDS: frozenset[EventDefinitionId] = frozenset({wp.ASSIST})
    # The system catalog's ``isShot`` definitions; Shot Blocked is seeded with ``isShot = false``.
    _SHOT_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {
            wp.GOAL,
            wp.SHOT_ON_GOAL,
            wp.SAVE,
            wp.MISSED_SHOT,
            wp.GOAL_CONCEDED,
            wp.OWN_GOAL,
            wp.PENALTY_MISSED,
            wp.WEAK_SHOT_ON_GOAL,
        }
    )
    # Whether a saved shot was weak is a judgement of the reviewer (#288). The analysis reports
    # every saved shot as Shot on Goal.
    _REVIEWER_ONLY_EVENT_IDS: frozenset[EventDefinitionId] = frozenset({wp.WEAK_SHOT_ON_GOAL})
    # A save is on the shot map, but its goalkeeper never releases the ball (#285).
    _SHOT_STOP_EVENT_IDS: frozenset[EventDefinitionId] = frozenset({wp.SAVE})
    # The shooter of a blocked shot held and released the ball, so Pass 2 handles it as a shot.
    _SHOT_ACTION_EVENT_IDS: frozenset[EventDefinitionId] = frozenset({wp.SHOT_BLOCKED})
    # Goalkeepers never contest the period-start swim-off.
    _FIELD_ONLY_EVENT_IDS: frozenset[EventDefinitionId] = frozenset({wp.SPRINT_WON, wp.SPRINT_LOST})
    # Whoever wins the swim-off makes the first ball touch that starts the period clock.
    _FIRST_TOUCH_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {wp.SPRINT_WON, wp.SPRINT_LOST}
    )
    # A save, a conceded goal, a field block or a committed penalty happens at the goal the tracked
    # team defends; a shot on goal (weak or not), a scored goal, a blocked or missed shot, an earned
    # penalty or a missed penalty at the goal it attacks. A missed shot or a missed penalty at the
    # tracked team's own goal is an opponent shot and is dropped.
    _GOAL_SIDE_RULES: Mapping[EventDefinitionId, GoalSideRule] = {
        wp.SAVE: GoalSideRule("defended", wp.SHOT_ON_GOAL),
        wp.SHOT_ON_GOAL: GoalSideRule("attacked", wp.SAVE),
        wp.GOAL_CONCEDED: GoalSideRule("defended", wp.GOAL),
        wp.GOAL: GoalSideRule("attacked", wp.GOAL_CONCEDED),
        wp.MISSED_SHOT: GoalSideRule("attacked", None),
        wp.FIELD_BLOCK: GoalSideRule("defended", wp.SHOT_BLOCKED),
        wp.SHOT_BLOCKED: GoalSideRule("attacked", wp.FIELD_BLOCK),
        wp.PENALTY_EARNED: GoalSideRule("attacked", wp.PENALTY_COMMITTED),
        wp.PENALTY_COMMITTED: GoalSideRule("defended", wp.PENALTY_EARNED),
        wp.PENALTY_MISSED: GoalSideRule("attacked", None),
        wp.WEAK_SHOT_ON_GOAL: GoalSideRule("attacked", None),
    }
    _TWIN_PAIRS: tuple[tuple[EventDefinitionId, EventDefinitionId], ...] = (
        (wp.GOAL, wp.GOAL_CONCEDED),
    )
    _LIVE_PLAY_WINDOW = LeadToGoalWindow(
        LIVE_PLAY_CAUSE, _WATER_POLO_LIVE_PLAY_LEAD_SEC, stoppage_allowed=False
    )
    # Exclusion -> Timeout -> Goal is a standard 6v5 pattern, so a stoppage keeps the link.
    _DISCIPLINARY_WINDOW = LeadToGoalWindow(
        DISCIPLINARY_CAUSE, _WATER_POLO_DISCIPLINARY_LEAD_SEC, stoppage_allowed=True
    )
    # Timeout is deliberately absent: it never causes a goal and must not shadow the Exclusion.
    _LEAD_TO_GOAL_WINDOWS: Mapping[EventDefinitionId, LeadToGoalWindow] = {
        wp.PLAYER_BEATEN: _LIVE_PLAY_WINDOW,
        wp.TURNOVER: _LIVE_PLAY_WINDOW,
        wp.BAD_PASS: _LIVE_PLAY_WINDOW,
        wp.BALL_UNDER: _LIVE_PLAY_WINDOW,
        wp.GOALKEEPER_ERROR: _LIVE_PLAY_WINDOW,
        wp.ASSIST: _LIVE_PLAY_WINDOW,
        wp.KEY_PASS: _LIVE_PLAY_WINDOW,
        wp.STEAL: _LIVE_PLAY_WINDOW,
        wp.EXCLUSION: _DISCIPLINARY_WINDOW,
        wp.EXCLUSION_EARNED: _DISCIPLINARY_WINDOW,
        wp.PENALTY_COMMITTED: _DISCIPLINARY_WINDOW,
        wp.PENALTY_EARNED: _DISCIPLINARY_WINDOW,
        wp.RED_CARD: _DISCIPLINARY_WINDOW,
    }
    # The outcomes of one shot that was not a goal. A penalty that was not scored is saved, blocked
    # or off target too, so its shot can be taken for any of the open-play outcomes (#275).
    _UNSCORED_SHOT_EVENT_IDS: frozenset[EventDefinitionId] = frozenset(
        {wp.SHOT_ON_GOAL, wp.MISSED_SHOT, wp.SHOT_BLOCKED, wp.PENALTY_MISSED}
    )
    _CONFUSABLE_SETS: tuple[frozenset[EventDefinitionId], ...] = (
        _UNSCORED_SHOT_EVENT_IDS,
        frozenset({wp.STEAL, wp.SAVE}),
        frozenset({wp.GOAL, wp.GOAL_CONCEDED}),
        frozenset({wp.SPRINT_WON, wp.SPRINT_LOST}),
    )
    # A rejected scored goal (crossbar or post rebound, save, block, miss, missed penalty) becomes
    # the shot it really was; a rejected conceded goal saved by the tracked goalkeeper becomes a
    # save (#212). Never the reverse: a shot or a save is never promoted to a goal by a relabel.
    _ONE_WAY_RELABELS: Mapping[EventDefinitionId, frozenset[EventDefinitionId]] = {
        wp.GOAL: _UNSCORED_SHOT_EVENT_IDS,
        wp.GOAL_CONCEDED: frozenset({wp.SAVE}),
    }
    _GOAL_CLIP_WINDOW = ClipWindow(_DEFAULT_EVENT_PRE_SEC, _WATER_POLO_GOAL_CLIP_POST_SEC)
    _POSSESSION_CLIP_WINDOW = ClipWindow(
        _DEFAULT_EVENT_PRE_SEC, _WATER_POLO_POSSESSION_CLIP_POST_SEC
    )
    _EVENT_CLIP_WINDOWS: Mapping[EventDefinitionId, ClipWindow] = {
        wp.GOAL: _GOAL_CLIP_WINDOW,
        wp.GOAL_CONCEDED: _GOAL_CLIP_WINDOW,
        wp.STEAL: _POSSESSION_CLIP_WINDOW,
        wp.SAVE: _POSSESSION_CLIP_WINDOW,
        wp.TURNOVER: _POSSESSION_CLIP_WINDOW,
        wp.BAD_PASS: _POSSESSION_CLIP_WINDOW,
        wp.BALL_UNDER: _POSSESSION_CLIP_WINDOW,
        wp.SPRINT_WON: _POSSESSION_CLIP_WINDOW,
        wp.SPRINT_LOST: _POSSESSION_CLIP_WINDOW,
    }
    _ANCHOR_CLIP_WINDOWS: Mapping[TimeAnchorType, ClipWindow] = {
        TimeAnchorType.PERIOD_START: ClipWindow(
            _DEFAULT_ANCHOR_PRE_SEC, _WATER_POLO_PERIOD_START_CLIP_POST_SEC
        ),
        TimeAnchorType.STOPPAGE_START: ClipWindow(
            _DEFAULT_ANCHOR_PRE_SEC, _WATER_POLO_STOPPAGE_START_CLIP_POST_SEC
        ),
        TimeAnchorType.STOPPAGE_END: ClipWindow(
            _WATER_POLO_STOPPAGE_END_CLIP_PRE_SEC, _WATER_POLO_STOPPAGE_END_CLIP_POST_SEC
        ),
    }
    # Shot-class events and goals reach back to the ball release Pass 1 timed too late (#205).
    _SHOT_PASS2_WINDOW = Pass2Window(
        _WATER_POLO_SHOT_PASS2_BEFORE_SEC, _WATER_POLO_SHOT_PASS2_AFTER_SEC
    )
    _PASS2_EVENT_WINDOWS: Mapping[EventDefinitionId, Pass2Window] = {
        wp.SHOT_ON_GOAL: _SHOT_PASS2_WINDOW,
        wp.MISSED_SHOT: _SHOT_PASS2_WINDOW,
        wp.SHOT_BLOCKED: _SHOT_PASS2_WINDOW,
        wp.GOAL: _SHOT_PASS2_WINDOW,
        wp.GOAL_CONCEDED: _SHOT_PASS2_WINDOW,
        wp.OWN_GOAL: _SHOT_PASS2_WINDOW,
        wp.PENALTY_MISSED: _SHOT_PASS2_WINDOW,
        wp.WEAK_SHOT_ON_GOAL: _SHOT_PASS2_WINDOW,
    }
    _GOAL_BACKTRACK_WINDOW = ClipWindow(
        _WATER_POLO_GOAL_BACKTRACK_PRE_SEC, _WATER_POLO_GOAL_BACKTRACK_POST_SEC
    )
    # Visual criteria of the goal back-tracking prompt (#213). The eligible causes of a goal
    # share its polarity, so scored-goal criteria only reach scored goals and conceded-goal
    # criteria only conceded goals.
    _GOAL_CAUSE_GUIDANCE: Mapping[EventDefinitionId, str] = {
        wp.ASSIST: (
            "a clear teammate pass that directly sets up the scoring shot, either "
            "catch-and-shoot or a pass to a breakaway finish. One or two strokes or ball pumps "
            "by the receiver before shooting still count; the passer is the acting player."
        ),
        wp.EXCLUSION_EARNED: (
            "an OPPONENT player is excluded for a non-technical foul drawn by a tracked player, "
            "leading to the power-play goal. Technical opponent exclusions (for example throwing "
            "the ball away or delay) never credit this cause."
        ),
        wp.EXCLUSION: (
            "a TRACKED player is excluded and swims to the re-entry area, leading to the "
            "power-play goal. An ordinary free throw is never this cause."
        ),
        wp.PLAYER_BEATEN: (
            "a specific tracked defender is visibly beaten 1v1 by the scorer or the final passer."
        ),
        wp.TURNOVER: (
            "a visible tracked-team loss of possession that directly starts the scoring attack."
        ),
        wp.BAD_PASS: (
            "a visible tracked-team loss of possession that directly starts the scoring attack."
        ),
    }
    _GOAL_STOPPAGE_RULES = GoalStoppageRules(
        pre_sec=_WATER_POLO_GOAL_STOPPAGE_PRE_SEC,
        post_sec=_WATER_POLO_GOAL_STOPPAGE_POST_SEC,
        drop_confidence=_WATER_POLO_GOAL_STOPPAGE_DROP_CONFIDENCE,
        min_goal_stoppage_sec=_WATER_POLO_MIN_GOAL_STOPPAGE_SEC,
        suspect_goal_stoppage_sec=_WATER_POLO_SUSPECT_STOPPAGE_SEC,
    )
    _DUPLICATE_SUPPRESSION_RULES = DuplicateSuppressionRules(
        same_definition_window_sec=_WATER_POLO_DUPLICATE_WINDOW_SEC,
        pair_rules=(
            DuplicatePairRule(_UNSCORED_SHOT_EVENT_IDS, _WATER_POLO_DUPLICATE_WINDOW_SEC),
            DuplicatePairRule(
                frozenset({wp.SAVE, wp.STEAL}),
                _WATER_POLO_SAVE_STEAL_DUPLICATE_WINDOW_SEC,
                same_conflict_group_only=True,
            ),
        ),
    )
    _PASS1_RULES: tuple[PromptRuleBlock, ...] = (
        PromptRuleBlock(
            title="Pool Orientation And Goal Side",
            rules=(
                "When the Clip Context states the resolved match orientation, it is "
                "authoritative: the tracked team defends that goal and attacks the opposite one "
                "for the whole period. Never contradict it.",
                "Otherwise, at the start of the chunk, locate the two goals and decide whether "
                "the TRACKED TEAM attacks the LEFT or the RIGHT goal (use the cap colors and the "
                "goalkeepers). Report it as `tracked_attack_direction` (`left`, `right` or "
                "`unknown`).",
                "Set `goal_side` on every event to the goal NEAREST the action as seen in the "
                "frame: `left` or `right`, or null when the action is not near either goal. "
                "`goal_side` is absolute: never derive it from team-relative wording such as "
                "`tracked_goal_area` or `opponent_goal_area`.",
                "Set `acting_team` on every event to `tracked`, `opponent` or `unknown`, based on "
                "the cap color of the acting player.",
            ),
        ),
        PromptRuleBlock(
            title="Goalkeeper Red Cap Rule",
            rules=(
                "Goalkeepers of BOTH teams wear RED caps. Never use the red cap to decide which "
                "team a player belongs to.",
                "A red cap defending near the goal the tracked team defends is the tracked "
                "team's goalkeeper.",
                "A red cap near the goal the tracked team attacks is the OPPONENT goalkeeper. "
                "When that goalkeeper stops a shot, the tracked team's event is a "
                "`Shot on Goal` and NOT a `Save`; never report a `Save` for the opponent "
                "goalkeeper.",
            ),
        ),
        PromptRuleBlock(
            title="Event Disambiguation",
            rules=(
                _SHOT_OUTCOME_RULE,
                "`Steal` vs `Save`: a `Steal` takes the ball from a field player; a `Save` is a "
                "stop by the tracked team's own goalkeeper of an opponent shot.",
                "Opponent misses: an opponent shot that misses the goal defended by the tracked "
                "team (wide, over the bar, or off the frame without a touch) is NOT a `Save`, NOT "
                "a NEGATIVE `Goal` and NOT a `Steal`. Report it only as the opponent's action "
                "with `acting_team` `opponent`, unless the tracked goalkeeper or a tracked player "
                "actually touches the ball.",
                "`Goal` POSITIVE vs `Goal` NEGATIVE: decide the polarity from the goal the ball "
                "ENTERED, never from the referee signal alone. A ball that enters "
                "the goal defended by the tracked team (the goal of the tracked team's red-cap "
                "goalkeeper) is ALWAYS the NEGATIVE `Goal`, even when the pool zone is the "
                "tracked team's own goal. A ball that enters the opponent's goal is ALWAYS the "
                "POSITIVE `Goal`.",
                "Only when the centre restart is visible in the chunk (it usually comes 15-50 s "
                "after the goal): after a goal the team that CONCEDED it restarts play from the "
                "center. If the tracked team restarts from the center, the tracked team "
                "conceded: report the NEGATIVE `Goal`. If the opponent restarts from the center, "
                "the tracked team scored: report the POSITIVE `Goal`.",
            ),
        ),
        PromptRuleBlock(
            title=_SHOT_TIMING_TITLE,
            rules=(
                "Timestamp every shot (`Shot on Goal`, `Shot Blocked`, `Missed Shot`) and every "
                "goal (`Goal` POSITIVE / NEGATIVE, `Own Goal`) at BALL RELEASE: the moment the "
                "shooter's hand releases the ball.",
                "NEVER timestamp a shot or a goal at the net impact, the goalpost or crossbar "
                "rebound, the field player's block, the goalkeeper save or the referee whistle; "
                "these come later than the release.",
            ),
        ),
        PromptRuleBlock(
            title="Exclusions",
            rules=(
                "An exclusion is signalled by a LONG referee whistle, the referee's arm pointing "
                "toward the re-entry corner, and the excluded player swimming to the re-entry "
                "area next to the goal line of their own team.",
                "`Exclusion` (NEGATIVE): a TRACKED-team player is excluded. `Exclusion Earned` "
                "(POSITIVE): an OPPONENT player is excluded after a tracked player drew the foul. "
                "Decide by the cap color of the player who swims to the re-entry area.",
                "An exclusion is NEVER a `Save` and NEVER a `Goal` of either polarity, even when "
                "it happens in front of a goal. Report the exclusion, not a goalkeeper action.",
                "The long exclusion whistle does NOT stop the clock: never report a "
                "`StoppageStart` / `StoppageEnd` pair for it; play continues with a numerical "
                "advantage.",
            ),
        ),
        PromptRuleBlock(
            title="Dead Time",
            rules=(
                "Do NOT report gameplay events during dead time: after a goal until the restart, "
                "during timeouts, penalty awards until the penalty throw, technical delays "
                "(injury, lost cap, goal or equipment fix, referee review), and between periods.",
                "A `StoppageStart` anchor marks a whistle that stops the clock (see the "
                "Stoppage Clock Rule); report events that happened before that whistle, never "
                "after it.",
            ),
        ),
        PromptRuleBlock(
            title="Conceded Goals",
            rules=(
                "A conceded goal (`Goal` NEGATIVE) is scored by the opponent into the goal "
                "defended by the tracked team. The acting player for a conceded goal is the "
                "tracked team's goalkeeper (red cap, near the tracked team's own goal). "
                "Provide `actor_bbox_normalized` around that goalkeeper whenever visible.",
            ),
        ),
    )
    _VERIFIER_RULES: tuple[PromptRuleBlock, ...] = (
        PromptRuleBlock(
            title="Goal Polarity Check",
            rules=(
                "Goalkeepers of BOTH teams wear RED caps; use the position of the red-cap "
                "goalkeeper to find which goal the tracked team defends. When a clip states the "
                "resolved match orientation of its period, trust it: the tracked team defends "
                "that goal and attacks the opposite one.",
                "A goal scored into the tracked team's DEFENDING goal (where its red-cap "
                "goalkeeper stands) MUST be the NEGATIVE `Goal` (conceded goal), NEVER the "
                "POSITIVE `Goal`. If a clip is labeled with the POSITIVE `Goal` but the ball "
                "entered the defended goal, answer `relabel` with the NEGATIVE `Goal`.",
                "A goal scored into the OPPONENT's goal MUST be the POSITIVE `Goal`. If it is "
                "labeled NEGATIVE, answer `relabel` with the POSITIVE `Goal`.",
                "Only if the centre restart happens to be visible: the team that CONCEDED a goal "
                "restarts play from the center, so the tracked team restarting from the center "
                "means a conceded (NEGATIVE) `Goal` and the opponent restarting from the center "
                "means the tracked team scored (POSITIVE) `Goal`. The restart normally comes "
                "15-50 s after the goal, long after the clip ends; never require it.",
                "For a conceded goal the scorer belongs to the opponent (`acting_team` "
                "`opponent`) and the actor cap color is the tracked goalkeeper's red.",
            ),
        ),
        PromptRuleBlock(
            title="Goal Confirmation Cues",
            rules=(
                "Goal clips run on for several seconds after the shot. Confirm a `Goal` "
                "(POSITIVE or NEGATIVE) from the post-goal stoppage cues visible in the clip, "
                "and report every cue you observe in `goal_cues`:",
                f"`{GoalCue.BALL_IN_NET.value}`: the ball stays in the net or clearly crosses "
                "behind the goal line;",
                f"`{GoalCue.REFEREE_GOAL_SIGNAL.value}`: the referee's goal whistle and goal "
                "arm signal;",
                f"`{GoalCue.GK_RETRIEVES_TO_CENTRE.value}`: the goalkeeper retrieves the ball "
                "from the net and passes it toward the centre instead of launching an attack;",
                f"`{GoalCue.TEAMS_RETURN_TO_HALVES.value}`: BOTH teams stop live play and swim "
                "back to their own halves to line up;",
                f"`{GoalCue.PERIOD_END.value}`: for a goal at the period buzzer, the period-end "
                "cues (horn or buzzer, teams leaving or lining up for the break) replace "
                f"`{GoalCue.TEAMS_RETURN_TO_HALVES.value}`;",
                f"`{GoalCue.PLAY_CONTINUES.value}`: live play continues after the shot (a "
                "rebound contest, a save and outlet, a counterattack, or a post or crossbar "
                "rebound staying in play).",
                f"A goal is confirmed when `{GoalCue.PLAY_CONTINUES.value}` is absent and "
                f"either `{GoalCue.BALL_IN_NET.value}` or "
                f"`{GoalCue.REFEREE_GOAL_SIGNAL.value}` is present, or at least two of the "
                "other cues are.",
                "When play continues, the shot was NOT a goal. For a tracked-team `Goal` "
                "(POSITIVE) whose ball hit the goalpost or crossbar or was saved by the opponent "
                "goalkeeper, answer `relabel` with `Shot on Goal`; when it was blocked by an "
                "opponent field player, answer `relabel` with `Shot Blocked`; when it missed wide "
                "or over the goal frame, answer `relabel` with `Missed Shot`.",
                "For a conceded `Goal` (NEGATIVE) that the tracked goalkeeper saved, answer "
                "`relabel` with `Save`. When the opponent shot missed or hit the goalpost or "
                "crossbar without a touch of the tracked goalkeeper, answer `drop`: never relabel "
                "a conceded goal to `Shot on Goal`.",
                "Set `goal_cues` to an array (possibly empty) for every `Goal` clip and to null "
                "for every other event clip and for every anchor clip.",
            ),
        ),
        PromptRuleBlock(
            title=_SHOT_OUTCOME_TITLE,
            rules=(
                _SHOT_OUTCOME_RULE,
                "Shots and goals are timestamped at BALL RELEASE, so the net impact, rebound, "
                "block, save or goal whistle normally comes 0.5-2.0 s AFTER the claimed moment. "
                "Never reject a shot or a goal only because the whistle or impact arrives shortly "
                "after the claimed release time.",
            ),
        ),
        PromptRuleBlock(
            title="Sprint Swim-Off Check",
            rules=(
                "`Sprint Won` vs `Sprint Lost`: the team whose swimmer gains control of the "
                "ball wins the sprint.",
                "A candidate labeled `Sprint Won` whose sprint the opponent's swimmer won is "
                "wrongly labeled: the tracked team LOST the sprint, so answer `relabel` with "
                "`Sprint Lost` (`acting_team` `tracked`, the tracked-team swimmer), never "
                "`drop`.",
                "A candidate labeled `Sprint Lost` whose sprint the opponent's swimmer won is "
                "correct: answer `keep`. Relabel a sprint only to a target listed in the clip's "
                "allowed relabel targets.",
            ),
        ),
    )
    _TEXT = Pass1PromptText(
        conceded_events_clause=(
            "(plus negative events conceded by the tracked team, such as a conceded goal) "
        ),
        active_players_label="Active players per team in water",
        audio_cues="(referee whistles, period horn/buzzer, goal whistle, shot-clock horn)",
        period_start_cue=(
            "the period clock starts at the first ball touch after the sprint swim-off whistle; "
            "report this anchor at the sprint swim-off WHISTLE, the pipeline moves it to the "
            "first touch"
        ),
        period_end_cue="end-of-period buzzer/horn",
        stoppage_start_cue=(
            "a whistle that stops the clock: goal, timeout, penalty award, technical delay or "
            "end of period, never a free throw, corner throw, goal throw or exclusion"
        ),
        stoppage_end_cue=(
            "the actual restart whistle when the ball is put back into live play, NOT the first "
            "whistle after a goal nor an earlier call-back, substitution or premature whistle"
        ),
    )
    _STOPPAGE_CLOCK_RULE = StoppageClockRule(
        clock_stopping_reasons=frozenset(
            {
                StoppageReason.GOAL,
                StoppageReason.TIMEOUT,
                StoppageReason.PENALTY,
                StoppageReason.TECHNICAL,
                StoppageReason.PERIOD_END,
            }
        ),
        excluded_reasons=frozenset(
            {
                StoppageReason.EXCLUSION,
                StoppageReason.FREE_THROW,
                StoppageReason.CORNER_THROW,
                StoppageReason.GOAL_THROW,
                StoppageReason.OTHER_WHISTLE,
            }
        ),
        reason_cues=(
            (StoppageReason.GOAL, "a goal scored or conceded"),
            (StoppageReason.TIMEOUT, "a team timeout requested by either team"),
            (StoppageReason.PENALTY, "a penalty award"),
            (
                StoppageReason.TECHNICAL,
                "a technical delay: injury, lost cap, goal or equipment fix, referee review",
            ),
            (StoppageReason.PERIOD_END, "the end of a period"),
            (
                StoppageReason.EXCLUSION,
                "an exclusion: the long whistle, play goes on with a numerical advantage",
            ),
            (StoppageReason.FREE_THROW, "an ordinary free throw"),
            (StoppageReason.CORNER_THROW, "a corner throw"),
            (StoppageReason.GOAL_THROW, "a goal throw"),
            (StoppageReason.OTHER_WHISTLE, "any other whistle that does not halt play"),
        ),
        restart_cues=(
            "Mark `StoppageEnd` ONLY on the actual restart whistle, when the ball is put back "
            "into live play.",
            "NOT on an earlier intermediate whistle of the same stoppage: a referee call-back "
            "of the players, a substitution warning or hurry whistle, or a premature whistle "
            "cut off before the ball is put in play.",
            "When several whistles sound during one stoppage, the restart is the one right "
            "after which the ball is in play and the players move with it.",
        ),
        penalty_cues=(
            "a referee whistle followed by an arm signal pointing to the 5 m line",
            "players clearing the 5 m zone while one shooter sets up in front of the goal",
        ),
        timeout_cues=(
            "a coach or team official requesting the timeout with a hand signal at the bench",
            "a referee timeout whistle and signal",
            "players of both teams swimming toward their benches",
        ),
    )

    @property
    def key(self) -> str:
        return "water_polo"

    @property
    def pass1_text(self) -> Pass1PromptText:
        return self._TEXT

    @property
    def goalkeeper_label_token(self) -> str | None:
        return "goalkeeper"

    @property
    def goalkeeper_cap_color(self) -> str | None:
        return self._GOALKEEPER_CAP_COLOR

    @property
    def sport_id(self) -> SportId | None:
        return wp.SPORT_ID

    @property
    def system_event_definition_ids(self) -> frozenset[EventDefinitionId]:
        return wp.SYSTEM_EVENT_DEFINITION_IDS

    @property
    def goalkeeper_position_ids(self) -> frozenset[PositionId]:
        return self._GOALKEEPER_POSITION_IDS

    @property
    def goalkeeper_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._GOALKEEPER_EVENT_IDS

    @property
    def field_only_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._FIELD_ONLY_EVENT_IDS

    @property
    def strict_goalkeeper_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._STRICT_GOALKEEPER_EVENT_IDS

    @property
    def goalkeeper_exclusion_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._GOALKEEPER_EXCLUSION_EVENT_IDS

    @property
    def disqualifying_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._DISQUALIFYING_EVENT_IDS

    @property
    def reviewer_only_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._REVIEWER_ONLY_EVENT_IDS

    @property
    def ball_action_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._BALL_ACTION_EVENT_IDS

    @property
    def non_possession_actor_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._NON_POSSESSION_ACTOR_EVENT_IDS

    @property
    def scorer_distinct_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._SCORER_DISTINCT_EVENT_IDS

    @property
    def shot_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._SHOT_EVENT_IDS

    @property
    def shot_action_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._SHOT_ACTION_EVENT_IDS

    @property
    def shot_stop_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._SHOT_STOP_EVENT_IDS

    @property
    def goalkeeper_exclusion_lookback_sec(self) -> float:
        return _WATER_POLO_EXCLUSION_LOOKBACK_SEC

    @property
    def conceded_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._CONCEDED_EVENT_IDS

    @property
    def polarity_example_ids(self) -> tuple[EventDefinitionId, EventDefinitionId] | None:
        return (wp.GOAL, wp.GOAL_CONCEDED)

    @property
    def pass1_rules(self) -> tuple[PromptRuleBlock, ...]:
        return self._PASS1_RULES

    @property
    def verifier_rules(self) -> tuple[PromptRuleBlock, ...]:
        return self._VERIFIER_RULES

    @property
    def verifier_confusable_sets(self) -> tuple[frozenset[EventDefinitionId], ...]:
        return self._CONFUSABLE_SETS

    @property
    def verifier_one_way_relabels(
        self,
    ) -> Mapping[EventDefinitionId, frozenset[EventDefinitionId]]:
        return self._ONE_WAY_RELABELS

    @property
    def stoppage_clock_rule(self) -> StoppageClockRule | None:
        return self._STOPPAGE_CLOCK_RULE

    @property
    def pass2_crop_subject(self) -> str:
        return "cropped Water Polo player head/cap frames"

    @property
    def pass2_occlusion_hint(self) -> str:
        return "water splash, blur, or angle"

    @property
    def cap_zone_geometry(self) -> CapZoneGeometry:
        return WATER_POLO_CAP_ZONE_GEOMETRY

    @property
    def water_mask_spec(self) -> WaterMaskSpec | None:
        return WATER_POLO_WATER_MASK_SPEC

    @property
    def cap_color_vote_spec(self) -> CapColorVoteSpec | None:
        return WATER_POLO_CAP_COLOR_VOTE_SPEC

    @property
    def period_start_lead_sec(self) -> float:
        # The sprint swim-off is contested between the start whistle and the first ball touch
        # (about 7-8 s); a PeriodStart anchored on the first touch must still own the sprint.
        return _WATER_POLO_SWIM_OFF_LEAD_SEC

    @property
    def first_touch_event_ids(self) -> frozenset[EventDefinitionId]:
        return self._FIRST_TOUCH_EVENT_IDS

    @property
    def first_touch_window_sec(self) -> float:
        return _WATER_POLO_SWIM_OFF_LEAD_SEC

    @property
    def first_touch_offset_sec(self) -> float:
        return _WATER_POLO_FIRST_TOUCH_OFFSET_SEC

    @property
    def min_stoppage_sec(self) -> float:
        return _WATER_POLO_MIN_STOPPAGE_SEC

    @property
    def suspect_stoppage_sec(self) -> float:
        return _WATER_POLO_SUSPECT_STOPPAGE_SEC

    @property
    def inferred_stoppage_sec(self) -> float:
        # A stoppage that lost its end is closed at the shortest plausible real duration.
        return _WATER_POLO_SUSPECT_STOPPAGE_SEC

    @property
    def live_play_contradiction_confidence(self) -> float:
        return _WATER_POLO_LIVE_PLAY_CONTRADICTION_CONFIDENCE

    def break_after_period_sec(self, period_number: int, periods_count: int) -> float:
        # World Aquatics: a short interval between periods and a longer half-time break.
        is_half_time = periods_count % 2 == 0 and period_number == periods_count // 2
        return _WATER_POLO_HALF_TIME_BREAK_SEC if is_half_time else _DEFAULT_PERIOD_BREAK_SEC

    @property
    def ends_swap_after_period(self) -> int | None:
        return _WATER_POLO_ENDS_SWAP_AFTER_PERIOD

    @property
    def goal_side_rules(self) -> Mapping[EventDefinitionId, GoalSideRule]:
        return self._GOAL_SIDE_RULES

    @property
    def orientation_twin_pairs(self) -> tuple[tuple[EventDefinitionId, EventDefinitionId], ...]:
        return self._TWIN_PAIRS

    @property
    def goal_event_ids(self) -> frozenset[EventDefinitionId]:
        return wp.GOAL_ROLE_EVENT_DEFINITION_IDS

    def verifier_event_window(self, event_definition_id: EventDefinitionId) -> ClipWindow:
        return self._EVENT_CLIP_WINDOWS.get(event_definition_id, DEFAULT_EVENT_CLIP_WINDOW)

    @property
    def verifier_event_windows(self) -> Mapping[EventDefinitionId, ClipWindow]:
        return self._EVENT_CLIP_WINDOWS

    def verifier_anchor_window(self, anchor_type: TimeAnchorType) -> ClipWindow:
        return self._ANCHOR_CLIP_WINDOWS.get(anchor_type, DEFAULT_ANCHOR_CLIP_WINDOW)

    @property
    def pass2_event_windows(self) -> Mapping[EventDefinitionId, Pass2Window]:
        return self._PASS2_EVENT_WINDOWS

    @property
    def goal_stoppage_rules(self) -> GoalStoppageRules | None:
        return self._GOAL_STOPPAGE_RULES

    @property
    def goal_backtrack_window(self) -> ClipWindow | None:
        return self._GOAL_BACKTRACK_WINDOW

    def goal_cause_guidance(self, event_definition_id: EventDefinitionId) -> str | None:
        return self._GOAL_CAUSE_GUIDANCE.get(event_definition_id)

    @property
    def duplicate_suppression_rules(self) -> DuplicateSuppressionRules | None:
        return self._DUPLICATE_SUPPRESSION_RULES

    def event_polarity(self, event_definition_id: EventDefinitionId) -> bool | None:
        if event_definition_id in wp.POSITIVE_EVENT_DEFINITION_IDS:
            return True
        if event_definition_id in wp.NEGATIVE_EVENT_DEFINITION_IDS:
            return False
        return None

    @property
    def lead_to_goal_windows(self) -> Mapping[EventDefinitionId, LeadToGoalWindow]:
        return self._LEAD_TO_GOAL_WINDOWS

    def goalkeeper_side_violation(
        self,
        event_definition_id: EventDefinitionId,
        tracked_attack_direction: str | None,
        pool_zone_hint: str | None,
    ) -> bool:
        """Flag goalkeeper events located on the goal the tracked team attacks.

        The tracked goalkeeper defends the goal opposite to the attack direction, so a
        goalkeeper event on the attacked side belongs to the opponent goalkeeper.
        ``pool_zone_hint`` may be an absolute zone hint or a bare goal side (``left``/``right``,
        the candidate's observed goal side).
        """
        if not self.is_goalkeeper_event(event_definition_id):
            return False
        attack_side = (tracked_attack_direction or "").strip().casefold()
        if attack_side not in (_SIDE_LEFT, _SIDE_RIGHT):
            return False
        return zone_side(pool_zone_hint) == attack_side


def zone_side(pool_zone_hint: str | None) -> Literal["left", "right"] | None:
    """Return ``left``/``right`` when the zone hint names exactly one side, else ``None``.

    Only absolute hints (``left_goal``, ``right_attack_zone``) name a side; relative hints such
    as ``tracked_goal`` or ``opponent_goal_area`` return ``None``.
    """
    hint = (pool_zone_hint or "").casefold()
    has_left, has_right = _SIDE_LEFT in hint, _SIDE_RIGHT in hint
    if has_left == has_right:
        return None
    return _SIDE_LEFT if has_left else _SIDE_RIGHT


_PROFILE_FACTORIES: Mapping[SportId, Callable[[], SportProfile]] = {
    wp.SPORT_ID: WaterPoloProfile,
}
"""Sport profile registry keyed by the system ``sportId``."""


def resolve_sport_profile(sport_id: SportId) -> SportProfile:
    """Resolve the profile registered for a system ``sportId``.

    Args:
        sport_id: ``sport.id`` of the snapshot.

    Returns:
        A fresh profile instance for the sport.

    Raises:
        UnsupportedSnapshotError: When no profile is registered for ``sport_id``.
    """
    factory = _PROFILE_FACTORIES.get(sport_id)
    if factory is None:
        supported = ", ".join(sorted(str(item) for item in _PROFILE_FACTORIES))
        raise UnsupportedSnapshotError(
            f"sport.id {sport_id} is not a supported system sport (supported: {supported})."
        )
    return factory()


def resolve_exclusion_duration_sec(
    profile: SportProfile, event_catalog: Iterable[EventDefinition]
) -> float:
    """Return how much active play time an excluded player misses (#282).

    The match snapshot decides. The duration of a disqualifying event, such as a red card, does
    not count: it tells how long the team is a player short, but the player never returns.

    Args:
        profile: Names the exclusion events and the default duration.
        event_catalog: Event definitions of the match snapshot.

    Returns:
        The longest ``penalty_duration_seconds`` of the exclusion events, or the default of the
        profile when the snapshot has none.
    """
    temporary_ids = profile.goalkeeper_exclusion_event_ids - profile.disqualifying_event_ids
    durations = [
        definition.penalty_duration_seconds
        for definition in event_catalog
        if definition.event_definition_id in temporary_ids
        and not definition.is_disqualifying
        and definition.penalty_duration_seconds is not None
    ]
    return float(max(durations, default=profile.goalkeeper_exclusion_lookback_sec))


def find_non_system_event_definition_ids(
    profile: SportProfile, event_definition_ids: Sequence[EventDefinitionId]
) -> list[EventDefinitionId]:
    """Return the ids, in input order, that are not system definitions of ``profile``."""
    allowlist = profile.system_event_definition_ids
    return [item for item in event_definition_ids if item not in allowlist]
