"""Sport-agnostic per-tracklet team classification from detector labels and cap color.

The classifier never hardcodes team colors: tracked/opponent colors come from runtime hints
and the goalkeeper token/color from the active :class:`SportProfile`. Two independent signals
vote per observation:

1. the detector label (``"White team"``, ``"Goalkeeper"``, ...), and
2. a lightweight HSV pixel vote on the head/cap zone of the same observation.

Every observation of a tracklet votes (#205): a tracklet only spans one Pass 2 window (5-5.5 s
by default), within which a cap color cannot change. The class therefore no longer depends on the
event time, so an anchored time cannot flip it. A vote split between both teams is reported as
``TEAM_VOTE_MIXED``, a hint that the tracker switched identities between two players.

With a :class:`~video_analyzer.sport.profile.CapColorVoteSpec` (#208), glare and local water
pixels are masked before the HSV shares are computed, and label votes that contradict strong HSV
evidence are down-weighted: the detector calls most blue caps white.

For the same reason a label alone does not exclude a player once the cap color was sampled and
speaks against it (#285): see :meth:`_VoteTally.is_exclusion_doubtful`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

import cv2
import numpy as np

from video_analyzer.pass2.cap_pixel_mask import ZoneColorSample, masked_zone_color_shares
from video_analyzer.pass2.color_constants import (
    COLOR_ZONE_BOTTOM_FRACTION,
    COLOR_ZONE_HORIZONTAL_INSET,
    COLOR_ZONE_TOP_FRACTION,
    GOALKEEPER_PANEL_MIN_SHARE,
    HSV_VOTE_WEIGHT,
    LABEL_VOTE_WEIGHT,
    MIN_COLOR_PIXEL_SHARE,
    MIN_HSV_OBSERVATIONS_TO_DOUBT_LABEL,
    MIN_HSV_VOTES_TO_OVERRIDE_OPPONENT_LABEL,
    MIN_MIXED_VOTE_OBSERVATIONS,
    MIN_ZONE_SIDE_PX,
    NAMED_COLOR_HSV_RANGES,
    OPPONENT_EXCLUSION_SHARE,
    TEAM_VOTE_MIXED_MAX_SHARE,
    TEAM_VOTE_MIXED_MIN_SHARE,
    TRACKED_CONFIRM_SHARE,
    UNRELIABLE_LABEL_COLOR,
    canonical_color,
    colors_in_text,
    normalize_color_name,
)
from video_analyzer.pass2.tracker import BBox, Tracklet, TrackletObservation, upper_body_cap_zone
from video_analyzer.sport.profile import (
    DEFAULT_CAP_ZONE_GEOMETRY,
    CapColorVoteSpec,
    CapZoneGeometry,
    WaterMaskSpec,
)

if TYPE_CHECKING:
    from video_analyzer.media.ffmpeg_client import ExtractedFrame
    from video_analyzer.sport.context import AnalysisContext

TEAM_VOTE_MIXED = "TEAM_VOTE_MIXED"
"""Debug diagnostic: the tracklet's votes are split between both teams (#205)."""


class TeamClass(StrEnum):
    """Team membership of a tracklet relative to the tracked team."""

    TRACKED = "tracked"
    OPPONENT = "opponent"
    GOALKEEPER = "goalkeeper"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class TeamEvidence:
    """Structured result of classifying one tracklet over all its observations."""

    team_class: TeamClass = TeamClass.UNKNOWN
    confidence: float = 0.0
    label_votes: dict[str, int] = field(default_factory=dict)
    hsv_votes: dict[str, int] = field(default_factory=dict)
    goalkeeper_evidence: bool = False
    observation_count: int = 0
    tracked_share: float = 0.0
    """Weighted share of votes (labels and cap color) pointing at the tracked team."""
    opponent_share: float = 0.0
    """Weighted share of votes pointing at the opponent; with ``tracked_share`` it sums to 1
    whenever any team vote was cast."""
    specular_pixel_share: float = 0.0
    """Mean share of the sampled head-zone pixels masked as glare (#208)."""
    water_pixel_share: float = 0.0
    """Mean share of the sampled head-zone pixels masked as water (#208)."""
    down_weighted_label: TeamClass | None = None
    """Team whose label votes were down-weighted against strong HSV evidence (#208)."""

    @property
    def vote_mixed(self) -> bool:
        """The team votes are split, e.g. after a tracker ID switch between two players.

        Needs at least two observations and a tracked share inside the mixed band.
        """
        has_team_votes = self.tracked_share + self.opponent_share > 0.0
        return (
            has_team_votes
            and self.observation_count >= MIN_MIXED_VOTE_OBSERVATIONS
            and TEAM_VOTE_MIXED_MIN_SHARE <= self.tracked_share <= TEAM_VOTE_MIXED_MAX_SHARE
        )

    @property
    def diagnostics(self) -> tuple[str, ...]:
        """Debug-only diagnostics of the vote; never used for a decision."""
        return (TEAM_VOTE_MIXED,) if self.vote_mixed else ()

    def to_debug_dict(self) -> dict[str, object]:
        """Return a JSON-serializable breakdown for debug artifacts."""
        return {
            "teamClass": str(self.team_class),
            "confidence": round(self.confidence, 4),
            "labelVotes": dict(self.label_votes),
            "hsvVotes": dict(self.hsv_votes),
            "goalkeeperEvidence": self.goalkeeper_evidence,
            "observationCount": self.observation_count,
            "trackedShare": round(self.tracked_share, 4),
            "opponentShare": round(self.opponent_share, 4),
            "maskedPixelShares": {
                "specular": round(self.specular_pixel_share, 4),
                "water": round(self.water_pixel_share, 4),
            },
            "downWeightedLabel": (
                None if self.down_weighted_label is None else str(self.down_weighted_label)
            ),
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True, slots=True)
class TeamClassificationSpec:
    """Colors, tokens and geometry the classifier votes against (no sport knowledge inside)."""

    tracked_color: str | None = None
    opponent_color: str | None = None
    goalkeeper_token: str | None = None
    goalkeeper_color: str | None = None
    geometry: CapZoneGeometry = DEFAULT_CAP_ZONE_GEOMETRY
    vote: CapColorVoteSpec | None = None
    """Glare/water masking and label down-weighting (#208); ``None`` keeps the plain vote."""
    water: WaterMaskSpec | None = None
    """#204 water color test that finds the local water reference of the masking."""

    @classmethod
    def from_context(cls, context: AnalysisContext) -> TeamClassificationSpec:
        """Build the spec from runtime hints and the sport profile of ``context``."""
        profile = context.profile
        return cls(
            tracked_color=context.hints.tracked_cap_color_hint,
            opponent_color=context.hints.opponent_cap_color_hint,
            goalkeeper_token=profile.goalkeeper_label_token,
            goalkeeper_color=profile.goalkeeper_cap_color,
            geometry=profile.cap_zone_geometry,
            vote=profile.cap_color_vote_spec,
            water=profile.water_mask_spec,
        )

    def goalkeeper_panel_color(self) -> str | None:
        """Canonical goalkeeper cap color usable as a *panel* signal on a team-color base.

        ``None`` when the sport has no goalkeeper cap color, the name is unknown, or the color
        equals a team color (then it cannot distinguish goalkeepers from field players).
        """
        goalkeeper = canonical_color(self.goalkeeper_color)
        team_colors = {canonical_color(self.tracked_color), canonical_color(self.opponent_color)}
        return goalkeeper if goalkeeper is not None and goalkeeper not in team_colors else None

    def hsv_palette(self) -> dict[str, TeamClass]:
        """Map each *known* canonical color to the team class it votes for.

        Unknown color names are skipped silently. When two roles share a color, the earlier
        role (tracked, opponent, goalkeeper) wins.
        """
        palette: dict[str, TeamClass] = {}
        roles = (
            (self.tracked_color, TeamClass.TRACKED),
            (self.opponent_color, TeamClass.OPPONENT),
            (self.goalkeeper_color, TeamClass.GOALKEEPER),
        )
        for name, team_class in roles:
            canonical = canonical_color(name)
            if canonical is not None:
                palette.setdefault(canonical, team_class)
        return palette


def head_zone_color_shares(
    frame_bgr: np.ndarray,
    box: BBox,
    color_names: list[str],
) -> dict[str, float]:
    """Return the pixel share of each canonical color inside ``box`` of a BGR frame.

    Args:
        frame_bgr: Decoded frame in BGR order.
        box: ``(x1, y1, x2, y2)`` zone in the frame's pixel coordinates.
        color_names: Canonical color names present in ``NAMED_COLOR_HSV_RANGES``.

    Returns:
        Mapping of color name to a 0..1 share; empty when the zone is too small or off-frame.
    """
    height, width = frame_bgr.shape[:2]
    x1, y1 = max(0, int(round(box[0]))), max(0, int(round(box[1])))
    x2, y2 = min(width, int(round(box[2]))), min(height, int(round(box[3])))
    if x2 - x1 < MIN_ZONE_SIDE_PX or y2 - y1 < MIN_ZONE_SIDE_PX:
        return {}
    hsv = cv2.cvtColor(frame_bgr[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
    total = float(hsv.shape[0] * hsv.shape[1])
    return {name: _color_pixel_count(hsv, name) / total for name in color_names}


def color_mask(hsv: np.ndarray, color_name: str) -> np.ndarray:
    """Binary (0/255) mask of the pixels inside the HSV ranges of a canonical color name."""
    mask = np.zeros(hsv.shape[:2], dtype=np.uint8)
    for rng in NAMED_COLOR_HSV_RANGES[color_name]:
        lower = np.array([rng.hue_min, rng.sat_min, rng.val_min], dtype=np.uint8)
        upper = np.array([rng.hue_max, rng.sat_max, rng.val_max], dtype=np.uint8)
        mask |= cv2.inRange(hsv, lower, upper)
    return mask


def _color_pixel_count(hsv: np.ndarray, color_name: str) -> int:
    return int(np.count_nonzero(color_mask(hsv, color_name)))


def dominant_head_color(
    frame_bgr: np.ndarray,
    box: BBox,
    color_names: list[str],
    min_share: float = MIN_COLOR_PIXEL_SHARE,
) -> str | None:
    """Return the named color covering the largest share of ``box`` (at least ``min_share``)."""
    shares = head_zone_color_shares(frame_bgr, box, color_names)
    if not shares:
        return None
    best_name = max(shares, key=lambda name: shares[name])
    return best_name if shares[best_name] >= min_share else None


def observation_head_zone(obs: TrackletObservation, geometry: CapZoneGeometry) -> BBox:
    """Return the unpadded head/cap zone of an observation (detected cap box when available)."""
    if obs.cap_bbox_xyxy is not None:
        return obs.cap_bbox_xyxy
    return upper_body_cap_zone(obs.bbox_xyxy, geometry)


def observation_color_zone(obs: TrackletObservation, geometry: CapZoneGeometry) -> BBox:
    """Return the zone sampled for cap color: the top-center of the detector box.

    A detected cap box is used as-is. Otherwise only the middle of the box width and its upper
    half are sampled, so face, skin and the water at the box edges do not dilute the vote.
    ``geometry`` only shapes the crop zone and is not used here.
    """
    del geometry
    if obs.cap_bbox_xyxy is not None:
        return obs.cap_bbox_xyxy
    x1, y1, x2, y2 = obs.bbox_xyxy
    width, height = x2 - x1, y2 - y1
    return (
        x1 + width * COLOR_ZONE_HORIZONTAL_INSET,
        y1 + height * COLOR_ZONE_TOP_FRACTION,
        x2 - width * COLOR_ZONE_HORIZONTAL_INSET,
        y1 + height * COLOR_ZONE_BOTTOM_FRACTION,
    )


@dataclass(slots=True)
class _VoteTally:
    """Weighted vote counts of one tracklet window (labels are noisy, HSV is trusted more)."""

    label_votes: Counter[TeamClass] = field(default_factory=Counter)
    hsv_votes: Counter[TeamClass] = field(default_factory=Counter)
    goalkeeper_label_flags: int = 0
    goalkeeper_hsv_flags: int = 0
    observations: int = 0
    hsv_observations: int = 0
    usable_hsv_samples: int = 0
    """Observations whose cap zone had pixels to judge, whatever their color (#285)."""
    masked_samples: int = 0
    specular_share_sum: float = 0.0
    water_share_sum: float = 0.0
    down_weighted_label: TeamClass | None = None
    """Team whose label votes count with ``down_weight_factor`` (#208)."""
    down_weight_factor: float = 1.0

    def add_masked_shares(self, sample: ZoneColorSample) -> None:
        """Accumulate what the glare and water masks removed from one observation (#208)."""
        self.masked_samples += 1
        self.specular_share_sum += sample.specular_share
        self.water_share_sum += sample.water_share

    def mean_masked_share(self, total: float) -> float:
        return total / self.masked_samples if self.masked_samples else 0.0

    def contradicted_label(self, vote: CapColorVoteSpec | None) -> TeamClass | None:
        """The team whose label votes contradict strong HSV evidence (#208), if any.

        HSV evidence is strong when enough observations cast a team vote and one team holds the
        configured share of them; the labels of the other team are then contradicted.
        """
        if vote is None:
            return None
        tracked = self.hsv_votes[TeamClass.TRACKED]
        opponent = self.hsv_votes[TeamClass.OPPONENT]
        total = tracked + opponent
        if total < vote.strong_hsv_min_votes:
            return None
        contradicted = None
        if opponent >= vote.strong_hsv_min_share * total:
            contradicted = TeamClass.TRACKED
        elif tracked >= vote.strong_hsv_min_share * total:
            contradicted = TeamClass.OPPONENT
        # Only labels that were actually cast can be down-weighted.
        return contradicted if contradicted and self.label_votes[contradicted] else None

    @property
    def tracked_promotion_blocked(self) -> bool:
        """True when the only tracked evidence is too thin to overrule an opponent label."""
        return (
            self.label_votes[TeamClass.OPPONENT] > 0
            and self.label_votes[TeamClass.TRACKED] == 0
            and self.hsv_votes[TeamClass.TRACKED] < MIN_HSV_VOTES_TO_OVERRIDE_OPPONENT_LABEL
        )

    def is_exclusion_doubtful(self, opponent_color: str | None) -> bool:
        """Tell whether only labels call the player an opponent, against the sampled cap color.

        An excluded player is lost for good, while an unknown one is still judged by position,
        ball and the cap reading. So labels do not exclude a player (#285) if

        * some observation shows a cap of the tracked team and none shows one of the opponent, or
        * the opponent wears the color that the detector also gives to other caps, and several
          sampled observations show no such cap.

        Without frames, or if all caps are too small to sample, the labels alone decide.
        """
        if self.usable_hsv_samples == 0 or self.hsv_votes[TeamClass.OPPONENT] > 0:
            return False
        if self.hsv_votes[TeamClass.TRACKED] > 0:
            return True
        return (
            canonical_color(opponent_color) == UNRELIABLE_LABEL_COLOR
            and self.usable_hsv_samples >= MIN_HSV_OBSERVATIONS_TO_DOUBT_LABEL
        )

    def class_weight(self, team_class: TeamClass) -> float:
        label_factor = self.down_weight_factor if team_class is self.down_weighted_label else 1.0
        return (
            LABEL_VOTE_WEIGHT * label_factor * self.label_votes[team_class]
            + HSV_VOTE_WEIGHT * self.hsv_votes[team_class]
        )

    @property
    def team_weight_total(self) -> float:
        """Weight of tracked and opponent votes only.

        Goalkeeper-class votes describe the role, not the team, so they must not dilute the
        tracked/opponent shares (an opponent label next to red cap panels stays opponent).
        """
        return self.class_weight(TeamClass.TRACKED) + self.class_weight(TeamClass.OPPONENT)

    @property
    def goalkeeper_ratio(self) -> float:
        """Strongest independent goalkeeper signal: label token or cap-color panels.

        Each signal is measured against the observations it could see, so a goalkeeper label is
        not discounted just because the cap-color vote shows only the team-color base.
        """
        label_ratio = self.goalkeeper_label_flags / max(1, self.observations)
        hsv_ratio = self.goalkeeper_hsv_flags / max(1, self.hsv_observations)
        return max(label_ratio, hsv_ratio)


@dataclass(frozen=True, slots=True)
class _HsvVote:
    """HSV result of one observation: a team-class vote and a goalkeeper-panel flag."""

    team_class: TeamClass | None = None
    goalkeeper_flag: bool = False
    sample: ZoneColorSample | None = None
    """Masked color sample (#208); ``None`` for the plain vote or an unsamplable zone."""
    is_usable: bool = False
    """Whether the zone had pixels to judge, even if they show no cap color (#285)."""


def _zone_sample(
    native: np.ndarray,
    obs: TrackletObservation,
    names: list[str],
    spec: TeamClassificationSpec,
) -> ZoneColorSample | None:
    """Color shares of the observation's color zone; masked when the spec has a vote spec."""
    zone = observation_color_zone(obs, spec.geometry)
    if spec.vote is None:
        shares = head_zone_color_shares(native, zone, names)
        return ZoneColorSample(shares) if shares else None
    return masked_zone_color_shares(native, zone, obs.bbox_xyxy, names, spec.vote, spec.water)


def _label_mentions(label: str, color: str | None) -> bool:
    """Return True when the detector label names ``color``, resolving color aliases.

    Known colors match through the alias table in both directions (a ``blue`` hint matches
    ``"Navy team"`` and a ``navy`` hint matches ``"Blue team"``). Unknown color names fall
    back to a plain substring match.
    """
    name = normalize_color_name(color)
    if not name:
        return False
    canonical = canonical_color(name)
    if canonical is not None:
        return canonical in colors_in_text(label)
    return name in label


def _label_vote(label: str, spec: TeamClassificationSpec) -> tuple[TeamClass | None, bool]:
    """Return ``(team vote, goalkeeper flag)`` for a detector label.

    A team color in the label takes priority over the goalkeeper token, but the token still
    raises the goalkeeper flag so goalkeeper events can be required to show such evidence.
    """
    token = (spec.goalkeeper_token or "").strip().lower()
    is_goalkeeper = bool(token) and token in label
    if _label_mentions(label, spec.opponent_color):
        return TeamClass.OPPONENT, is_goalkeeper
    if _label_mentions(label, spec.tracked_color):
        return TeamClass.TRACKED, is_goalkeeper
    return (TeamClass.GOALKEEPER if is_goalkeeper else None), is_goalkeeper


class TeamClassifier:
    """Weighted vote classifier over all observations of a tracklet.

    Detector labels carry a lower weight than head-zone HSV votes (``LABEL_VOTE_WEIGHT`` vs
    ``HSV_VOTE_WEIGHT``) because the detector frequently mislabels cap colors. Without frames
    only labels vote, which reduces to plain label shares.
    """

    def __init__(
        self,
        min_pixel_share: float = MIN_COLOR_PIXEL_SHARE,
        opponent_share: float = OPPONENT_EXCLUSION_SHARE,
        tracked_share: float = TRACKED_CONFIRM_SHARE,
    ) -> None:
        self._min_pixel_share = min_pixel_share
        self._opponent_share = opponent_share
        self._tracked_share = tracked_share

    def classify(
        self,
        tracklet: Tracklet,
        frames_by_index: Mapping[int, ExtractedFrame] | None,
        spec: TeamClassificationSpec,
    ) -> TeamEvidence:
        """Classify one tracklet from all its observations (see :meth:`classify_tracklets`)."""
        return self.classify_tracklets((tracklet,), frames_by_index, spec)[tracklet.track_id]

    def classify_tracklets(
        self,
        tracklets: Sequence[Tracklet],
        frames_by_index: Mapping[int, ExtractedFrame] | None,
        spec: TeamClassificationSpec,
    ) -> dict[int, TeamEvidence]:
        """Classify every tracklet from all of its observations in the Pass 2 window.

        Frames are visited in index order and each native frame is decoded at most once for all
        tracklets, then released, so a full-window vote costs one decode per window frame.

        Args:
            tracklets: Tracklets of one Pass 2 window.
            frames_by_index: Frames keyed by index for HSV voting; ``None`` disables HSV.
            spec: Colors, goalkeeper token and head-zone geometry to vote against.

        Returns:
            :class:`TeamEvidence` per track id; ``UNKNOWN`` when no signal is available.
        """
        tallies = {t.track_id: _VoteTally(observations=len(t.observations)) for t in tracklets}
        by_frame: dict[int, list[tuple[_VoteTally, TrackletObservation]]] = {}
        for tracklet in tracklets:
            tally = tallies[tracklet.track_id]
            for obs in tracklet.observations:
                self._add_label_vote(tally, obs, spec)
                by_frame.setdefault(obs.frame_index, []).append((tally, obs))
        palette = spec.hsv_palette()
        if frames_by_index is not None and palette:
            for frame_index in sorted(by_frame):
                self._add_frame_hsv_votes(
                    frames_by_index.get(frame_index), by_frame[frame_index], palette, spec
                )
        return {track_id: self._resolve(tally, spec) for track_id, tally in tallies.items()}

    def _add_frame_hsv_votes(
        self,
        frame: ExtractedFrame | None,
        items: list[tuple[_VoteTally, TrackletObservation]],
        palette: dict[str, TeamClass],
        spec: TeamClassificationSpec,
    ) -> None:
        """Cast the HSV vote of every observation on one frame, decoding the frame once."""
        if frame is None:
            return
        native = frame.native_bgr()
        panel_color = spec.goalkeeper_panel_color()
        for tally, obs in items:
            tally.hsv_observations += 1
            hsv = self._hsv_vote(native, obs, palette, panel_color, spec)
            if hsv.team_class is not None:
                tally.hsv_votes[hsv.team_class] += 1
            tally.usable_hsv_samples += int(hsv.is_usable)
            tally.goalkeeper_hsv_flags += int(hsv.goalkeeper_flag)
            if hsv.sample is not None:
                tally.add_masked_shares(hsv.sample)

    @staticmethod
    def _add_label_vote(
        tally: _VoteTally, obs: TrackletObservation, spec: TeamClassificationSpec
    ) -> None:
        team_vote, is_goalkeeper = _label_vote(obs.raw_class_name.strip().lower(), spec)
        if team_vote is not None:
            tally.label_votes[team_vote] += 1
        tally.goalkeeper_label_flags += int(is_goalkeeper)

    def _hsv_vote(
        self,
        native: np.ndarray,
        obs: TrackletObservation,
        palette: dict[str, TeamClass],
        panel_color: str | None,
        spec: TeamClassificationSpec,
    ) -> _HsvVote:
        """Vote for the dominant named cap color and flag small goalkeeper-color panels.

        Bi-colored goalkeeper caps show a team-color base with small goalkeeper-color panels:
        the base wins the team vote while the panels still raise the goalkeeper flag. Panels
        without any dominant base color vote for the goalkeeper class itself.
        """
        names = list(palette) + (
            [panel_color] if panel_color and panel_color not in palette else []
        )
        sample = _zone_sample(native, obs, names, spec)
        shares = sample.shares if sample is not None else {}
        masked = sample if spec.vote is not None else None
        if not shares:
            return _HsvVote(sample=masked)
        winner = max(palette, key=lambda name: shares[name])
        team_class = palette[winner] if shares[winner] >= self._min_pixel_share else None
        panel_flag = (
            bool(panel_color) and shares.get(panel_color, 0.0) >= GOALKEEPER_PANEL_MIN_SHARE
        )
        if team_class is None and panel_flag:
            team_class = TeamClass.GOALKEEPER
        has_goalkeeper_color = panel_flag or team_class is TeamClass.GOALKEEPER
        return _HsvVote(team_class, has_goalkeeper_color, masked, is_usable=True)

    def _resolve(self, tally: _VoteTally, spec: TeamClassificationSpec) -> TeamEvidence:
        vote = spec.vote
        tally.down_weighted_label = tally.contradicted_label(vote)
        if vote is not None and tally.down_weighted_label is not None:
            tally.down_weight_factor = vote.contradicting_label_weight
        team_total = tally.team_weight_total
        opponent_share = tally.class_weight(TeamClass.OPPONENT) / team_total if team_total else 0.0
        tracked_share = tally.class_weight(TeamClass.TRACKED) / team_total if team_total else 0.0
        goalkeeper_evidence = tally.goalkeeper_ratio >= self._tracked_share
        team_class, confidence = self._pick_class(
            opponent_share,
            tracked_share,
            goalkeeper_evidence,
            tracked_promotion_blocked=tally.tracked_promotion_blocked,
            exclusion_doubtful=tally.is_exclusion_doubtful(spec.opponent_color),
        )
        return TeamEvidence(
            team_class=team_class,
            confidence=round(confidence, 4),
            label_votes={str(k): v for k, v in tally.label_votes.items()},
            hsv_votes={str(k): v for k, v in tally.hsv_votes.items()},
            goalkeeper_evidence=goalkeeper_evidence,
            observation_count=tally.observations,
            tracked_share=tracked_share,
            opponent_share=opponent_share,
            specular_pixel_share=tally.mean_masked_share(tally.specular_share_sum),
            water_pixel_share=tally.mean_masked_share(tally.water_share_sum),
            down_weighted_label=tally.down_weighted_label,
        )

    def _pick_class(
        self,
        opponent_share: float,
        tracked_share: float,
        goalkeeper_evidence: bool,
        *,
        tracked_promotion_blocked: bool = False,
        exclusion_doubtful: bool = False,
    ) -> tuple[TeamClass, float]:
        """Resolve the class from team identity, with goalkeeper role as a separate signal.

        ``opponent_share`` and ``tracked_share`` are shares of the tracked/opponent votes only.

        * Opponent share at or above the exclusion share is ``OPPONENT``, also for an opponent
          goalkeeper (opponent label or base color plus goalkeeper panels).
        * Tracked evidence is ``GOALKEEPER`` when goalkeeper evidence accompanies it (a
          ``White Goalkeeper`` label or a tracked base with red panels), else ``TRACKED``.
        * Goalkeeper evidence without tracked evidence (solid red cap, generic ``Goalkeeper``
          label shared by both teams) stays ``UNKNOWN``; the evidence flag is still reported so
          the actor matcher keeps the tracklet eligible for goalkeeper events.

        ``tracked_promotion_blocked`` keeps a tracklet the detector explicitly called
        ``opponent`` at ``UNKNOWN`` unless several HSV observations say tracked.
        ``exclusion_doubtful`` keeps it there too when no sampled cap confirms these labels.
        """
        if opponent_share >= self._opponent_share and not exclusion_doubtful:
            return TeamClass.OPPONENT, opponent_share
        if tracked_share >= self._tracked_share and not tracked_promotion_blocked:
            team_class = TeamClass.GOALKEEPER if goalkeeper_evidence else TeamClass.TRACKED
            return team_class, tracked_share
        return TeamClass.UNKNOWN, max(opponent_share, tracked_share)
