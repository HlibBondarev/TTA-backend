"""Tests for sport-agnostic team classification (detector label votes and HSV cap-color votes)."""

from __future__ import annotations

from dataclasses import replace

import cv2
import numpy as np
import pytest

from tests.support import make_context
from video_analyzer.media.ffmpeg_client import ExtractedFrame
from video_analyzer.pass2.color_constants import (
    OPPONENT_EXCLUSION_SHARE,
    TEAM_VOTE_MIXED_MAX_SHARE,
    TEAM_VOTE_MIXED_MIN_SHARE,
    canonical_color,
    colors_match,
)
from video_analyzer.pass2.team_classifier import (
    TEAM_VOTE_MIXED,
    TeamClass,
    TeamClassificationSpec,
    TeamClassifier,
    TeamEvidence,
    dominant_head_color,
    head_zone_color_shares,
)
from video_analyzer.pass2.tracker import Tracklet, TrackletObservation
from video_analyzer.sport import DefaultProfile, WaterPoloProfile

# BGR patches: OpenCV hue 0-179, so pure blue is hue 120 and pure red is hue 0.
WHITE = (255, 255, 255)
BLUE = (200, 40, 10)
NAVY = (90, 20, 5)
RED = (20, 20, 220)
POOL_WATER = (200, 190, 40)
BACKGROUND = (100, 100, 100)

PLAYER_BOX = (50.0, 40.0, 150.0, 160.0)
# Default geometry head zone of PLAYER_BOX: x 60..140, y 40..94.
HEAD_ZONE = (60, 40, 140, 94)
EVENT_TIME = 10.0


def _spec(**overrides) -> TeamClassificationSpec:
    values = {
        "tracked_color": "white",
        "opponent_color": "blue",
        "goalkeeper_token": "goalkeeper",
        "goalkeeper_color": "red",
    }
    values.update(overrides)
    return TeamClassificationSpec(**values)


def _frame(index: int, color: tuple[int, int, int] | None) -> ExtractedFrame:
    image = np.full((200, 200, 3), BACKGROUND, dtype=np.uint8)
    if color is not None:
        x1, y1, x2, y2 = HEAD_ZONE
        image[y1:y2, x1:x2] = color
    return ExtractedFrame(index=index, video_time_sec=EVENT_TIME + 0.25 * index, image_bgr=image)


def _observation(index: int, label: str, time_sec: float | None = None) -> TrackletObservation:
    return TrackletObservation(
        frame_index=index,
        video_time_sec=EVENT_TIME + 0.25 * index if time_sec is None else time_sec,
        bbox_xyxy=PLAYER_BOX,
        confidence=0.9,
        raw_class_name=label,
    )


def _tracklet(labels: list[str]) -> Tracklet:
    return Tracklet(1, [_observation(i, label) for i, label in enumerate(labels)])


def _classify(labels: list[str], colors=None, spec=None):
    frames = None
    if colors is not None:
        frames = {i: _frame(i, color) for i, color in enumerate(colors)}
    return TeamClassifier().classify(_tracklet(labels), frames, spec or _spec())


# --------------------------------------------------------------------- detector label votes


def test_label_votes_classify_tracked_team() -> None:
    evidence = _classify(["White team"] * 4)

    assert evidence.team_class is TeamClass.TRACKED
    assert evidence.confidence == pytest.approx(1.0)
    assert evidence.label_votes == {"tracked": 4}
    assert evidence.hsv_votes == {}


def test_label_votes_classify_opponent_at_sixty_percent_share() -> None:
    evidence = _classify(["Blue team"] * 3 + ["White team"] * 2)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.confidence == pytest.approx(0.6)


def test_label_votes_below_opponent_share_are_not_excluded() -> None:
    evidence = _classify(["Blue team"] * 2 + ["White team"] * 3)

    assert evidence.team_class is TeamClass.TRACKED


def test_goalkeeper_token_without_team_color_is_unknown_with_goalkeeper_evidence() -> None:
    evidence = _classify(["Goalkeeper"] * 3)

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.goalkeeper_evidence is True
    assert evidence.tracked_share == 0.0


def test_team_colored_goalkeeper_label_is_our_goalkeeper_with_tracked_share() -> None:
    evidence = _classify(["White Goalkeeper"] * 3)

    assert evidence.team_class is TeamClass.GOALKEEPER
    assert evidence.goalkeeper_evidence is True
    assert evidence.tracked_share == pytest.approx(1.0)


def test_unlabeled_player_is_unknown_without_votes() -> None:
    evidence = _classify(["Player"] * 3)

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.confidence == 0.0
    assert evidence.goalkeeper_evidence is False


def test_team_colors_come_from_hints_not_from_hardcoded_names() -> None:
    spec = _spec(tracked_color="green", opponent_color="yellow", goalkeeper_token=None)

    assert _classify(["Green team"] * 2, spec=spec).team_class is TeamClass.TRACKED
    assert _classify(["Yellow team"] * 2, spec=spec).team_class is TeamClass.OPPONENT
    assert _classify(["White team"] * 2, spec=spec).team_class is TeamClass.UNKNOWN


def test_every_observation_of_the_window_votes() -> None:
    # Before #205 only the +-1.0 s around the event time voted, so this was TRACKED on 1 vote.
    tracklet = Tracklet(
        1,
        [
            _observation(0, "Blue team", time_sec=EVENT_TIME - 3.0),
            _observation(1, "Blue team", time_sec=EVENT_TIME + 2.0),
            _observation(2, "White team", time_sec=EVENT_TIME + 0.5),
        ],
    )

    evidence = TeamClassifier().classify(tracklet, None, _spec())

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.observation_count == 3
    assert evidence.opponent_share == pytest.approx(2 / 3)
    assert evidence.tracked_share == pytest.approx(1 / 3)


def test_class_is_the_same_for_event_times_at_either_end_of_the_tracklet() -> None:
    # A track active at 35.0-37.8 s: release at 37.0 s, Pass 1 at 39.0 s (event_002). The old
    # +-1.0 s window classified it on its last observation only when centred on 39.0 s.
    labels = ["White team"] * 10 + ["Blue team"]
    tracklet = Tracklet(
        1, [_observation(i, label, time_sec=35.0 + 0.25 * i) for i, label in enumerate(labels)]
    )
    classifier = TeamClassifier()

    first = classifier.classify(tracklet, None, _spec())
    batched = classifier.classify_tracklets([tracklet], None, _spec())[tracklet.track_id]

    assert first.team_class is TeamClass.TRACKED
    assert first.observation_count == len(labels)
    assert batched == first


def test_batch_classification_decodes_each_frame_once_for_all_tracklets() -> None:
    decodes: list[int] = []

    class _CountingFrame(ExtractedFrame):
        def native_bgr(self) -> np.ndarray:
            decodes.append(self.index)
            return super().native_bgr()

    frames = {}
    for i in range(3):
        base = _frame(i, WHITE)
        frames[i] = _CountingFrame(
            index=i, video_time_sec=base.video_time_sec, image_bgr=base.image_bgr
        )
    first = Tracklet(1, [_observation(i, "Player") for i in range(3)])
    second = Tracklet(2, [_observation(i, "Player") for i in range(3)])

    teams = TeamClassifier().classify_tracklets([first, second], frames, _spec())

    assert sorted(decodes) == [0, 1, 2]
    assert teams[1].team_class is TeamClass.TRACKED
    assert teams[1] == teams[2]


def test_split_vote_is_reported_as_team_vote_mixed() -> None:
    # Two players under one track id: half white caps, half blue caps.
    labels = ["White team"] * 3 + ["Blue team"] * 3

    evidence = TeamClassifier().classify(_tracklet(labels), None, _spec())

    assert evidence.tracked_share == pytest.approx(0.5)
    assert evidence.opponent_share == pytest.approx(0.5)
    assert evidence.vote_mixed is True
    assert evidence.diagnostics == (TEAM_VOTE_MIXED,)
    assert evidence.to_debug_dict()["diagnostics"] == [TEAM_VOTE_MIXED]
    assert evidence.to_debug_dict()["opponentShare"] == pytest.approx(0.5)


@pytest.mark.parametrize(
    "labels",
    [
        ["White team"] * 4,
        ["White team"] * 4 + ["Blue team"],
        ["Player"] * 4,
    ],
    ids=["unanimous", "clear-majority", "no-team-votes"],
)
def test_clear_or_absent_votes_are_not_mixed(labels: list[str]) -> None:
    evidence = TeamClassifier().classify(_tracklet(labels), None, _spec())

    assert evidence.vote_mixed is False
    assert evidence.diagnostics == ()


def test_a_single_observation_is_never_mixed() -> None:
    # One frame where label and cap color disagree is no evidence of two players.
    frames = {0: _frame(0, BLUE)}

    evidence = TeamClassifier().classify(_tracklet(["White team"]), frames, _spec())

    assert TEAM_VOTE_MIXED_MIN_SHARE <= evidence.tracked_share <= TEAM_VOTE_MIXED_MAX_SHARE
    assert evidence.vote_mixed is False


# -------------------------------------------------------------------- HSV cap-color voting


@pytest.mark.parametrize(
    ("patch", "expected", "vote"),
    [
        (WHITE, TeamClass.TRACKED, "tracked"),
        (BLUE, TeamClass.OPPONENT, "opponent"),
        (RED, TeamClass.UNKNOWN, "goalkeeper"),
    ],
)
def test_hsv_votes_classify_unlabeled_players_by_cap_color(patch, expected, vote) -> None:
    evidence = _classify(["Player"] * 3, colors=[patch] * 3)

    assert evidence.team_class is expected
    assert evidence.label_votes == {}
    assert evidence.hsv_votes == {vote: 3}
    assert evidence.goalkeeper_evidence is (vote == "goalkeeper")


def test_navy_cap_votes_for_blue_opponent() -> None:
    evidence = _classify(["Player"] * 3, colors=[NAVY] * 3, spec=_spec(opponent_color="navy"))

    assert evidence.team_class is TeamClass.OPPONENT


def test_pool_water_does_not_vote_for_blue_or_any_named_cap_color() -> None:
    evidence = _classify(["Player"] * 3, colors=[POOL_WATER] * 3)

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.hsv_votes == {}


def test_hsv_vote_overrides_missing_label_evidence_to_exclude_opponent_cap() -> None:
    evidence = _classify(["Player", "Player", "White team"], colors=[BLUE, BLUE, BLUE])

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.hsv_votes == {"opponent": 3}


def test_unknown_color_names_are_skipped_silently() -> None:
    spec = _spec(tracked_color="magenta", opponent_color="chartreuse", goalkeeper_color=None)

    evidence = _classify(["Player"] * 2, colors=[WHITE, BLUE], spec=spec)

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.hsv_votes == {}
    assert spec.hsv_palette() == {}


def test_hsv_is_disabled_without_frames() -> None:
    evidence = TeamClassifier().classify(_tracklet(["Player"] * 3), None, _spec())

    assert evidence.team_class is TeamClass.UNKNOWN


def test_detected_cap_box_is_preferred_over_estimated_head_zone() -> None:
    frame = _frame(0, None)
    frame.image_bgr[120:150, 70:130] = BLUE
    obs = TrackletObservation(
        0, EVENT_TIME, PLAYER_BOX, 0.9, "Player", cap_bbox_xyxy=(70.0, 120.0, 130.0, 150.0)
    )

    evidence = TeamClassifier().classify(Tracklet(1, [obs]), {0: frame}, _spec())

    assert evidence.team_class is TeamClass.OPPONENT


# ------------------------------------------------------------------------- helpers and spec


def test_head_zone_color_shares_and_dominant_color() -> None:
    image = _frame(0, WHITE).image_bgr

    shares = head_zone_color_shares(image, tuple(float(v) for v in HEAD_ZONE), ["white", "blue"])

    assert shares["white"] == pytest.approx(1.0)
    assert shares["blue"] == pytest.approx(0.0)
    assert dominant_head_color(image, tuple(float(v) for v in HEAD_ZONE), ["white", "blue"]) == (
        "white"
    )
    assert head_zone_color_shares(image, (0.0, 0.0, 2.0, 2.0), ["white"]) == {}


def test_color_aliases_and_matching() -> None:
    assert canonical_color("Navy") == "blue"
    assert canonical_color("dark-blue") == "blue"
    assert canonical_color("magenta") is None
    assert colors_match("navy", "Blue")
    assert colors_match("teal", " TEAL ")
    assert not colors_match("white", "blue")
    assert not colors_match(None, "white")


def test_spec_from_context_reads_hints_and_profile_without_hardcoding() -> None:
    water_polo = TeamClassificationSpec.from_context(make_context(profile=WaterPoloProfile()))
    neutral = TeamClassificationSpec.from_context(make_context(profile=DefaultProfile()))

    assert (water_polo.tracked_color, water_polo.opponent_color) == ("white", "blue")
    assert water_polo.goalkeeper_token == "goalkeeper"
    assert water_polo.goalkeeper_color == "red"
    assert neutral.goalkeeper_token is None
    assert neutral.goalkeeper_color is None
    assert water_polo.geometry.top_fraction > neutral.geometry.top_fraction


# ------------------------------------------------- weighted votes: HSV outweighs noisy labels


def _hsv_bgr(hue: int, sat: int, val: int) -> tuple[int, int, int]:
    pixel = cv2.cvtColor(np.uint8([[[hue, sat, val]]]), cv2.COLOR_HSV2BGR)[0, 0]
    return int(pixel[0]), int(pixel[1]), int(pixel[2])


# Colors measured on dim Clip 1 footage (see color_constants for the calibration notes).
DIM_WATER = _hsv_bgr(101, 105, 97)
DIM_NAVY_CAP = _hsv_bgr(106, 56, 76)
DIM_WHITE_CAP = _hsv_bgr(25, 30, 118)
WARM_SKIN = _hsv_bgr(10, 80, 140)
CRIMSON = _hsv_bgr(176, 200, 140)

# Color zone of PLAYER_BOX: middle 50% of the width, top 5%-50% of the height.
COLOR_ZONE = (75, 46, 125, 100)


def _zone_frame(index: int, base, panel=None) -> ExtractedFrame:
    """Frame whose color zone is ``base``, with an optional ``(height_share, color)`` panel."""
    image = np.full((200, 200, 3), BACKGROUND, dtype=np.uint8)
    x1, y1, x2, y2 = COLOR_ZONE
    image[y1:y2, x1:x2] = base
    if panel is not None:
        share, color = panel
        image[y1 : y1 + max(1, int(round((y2 - y1) * share))), x1:x2] = color
    return ExtractedFrame(index=index, video_time_sec=EVENT_TIME + 0.25 * index, image_bgr=image)


def _classify_zone(labels, base, panel=None, spec=None) -> TeamEvidence:
    frames = {i: _zone_frame(i, base, panel) for i in range(len(labels))}
    return TeamClassifier().classify(_tracklet(labels), frames, spec or _spec())


def test_white_labeled_tracklet_with_blue_cap_color_is_classified_as_opponent() -> None:
    evidence = _classify(["White team"] * 4, colors=[BLUE] * 4)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.confidence == pytest.approx(0.65)
    assert evidence.confidence >= OPPONENT_EXCLUSION_SHARE
    assert evidence.label_votes == {"tracked": 4}
    assert evidence.hsv_votes == {"opponent": 4}


def test_navy_cap_mislabeled_white_is_opponent_on_dim_footage_colors() -> None:
    evidence = _classify_zone(["White team"] * 3, DIM_NAVY_CAP)

    assert evidence.team_class is TeamClass.OPPONENT


def test_label_only_classification_is_unchanged_without_frames() -> None:
    labeled = TeamClassifier().classify(_tracklet(["White team"] * 4), None, _spec())

    assert labeled.team_class is TeamClass.TRACKED
    assert labeled.confidence == pytest.approx(1.0)


def test_sparse_opponent_hsv_votes_do_not_flip_a_consistently_labeled_tracklet() -> None:
    labels = ["White team"] * 5
    frames = {0: _frame(0, BLUE), 1: _frame(1, BLUE), 2: _frame(2, None)}
    tracklet = Tracklet(1, [_observation(i, label) for i, label in enumerate(labels)])

    evidence = TeamClassifier().classify(tracklet, frames, _spec())

    assert evidence.hsv_votes == {"opponent": 2}
    assert evidence.team_class is TeamClass.TRACKED


def test_agreeing_label_and_hsv_votes_reinforce_each_other() -> None:
    evidence = _classify(["White team"] * 3, colors=[WHITE] * 3)

    assert evidence.team_class is TeamClass.TRACKED
    assert evidence.confidence == pytest.approx(1.0)


# ---------------------------------------------------- calibrated colors: water vs caps


def test_dim_pool_water_never_votes_for_any_cap_color() -> None:
    evidence = _classify_zone(["Player"] * 3, DIM_WATER)

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.hsv_votes == {}


def test_dim_white_cap_votes_for_the_tracked_team() -> None:
    evidence = _classify_zone(["Player"] * 3, DIM_WHITE_CAP)

    assert evidence.team_class is TeamClass.TRACKED
    assert evidence.hsv_votes == {"tracked": 3}


def test_dim_navy_cap_votes_for_the_blue_opponent() -> None:
    evidence = _classify_zone(["Player"] * 3, DIM_NAVY_CAP)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.hsv_votes == {"opponent": 3}


def test_cap_color_is_sampled_in_the_top_center_of_the_box_only() -> None:
    image = np.full((200, 200, 3), DIM_WATER, dtype=np.uint8)
    image[46:100, 75:125] = WHITE
    image[130:160, 50:150] = BLUE  # shoulders/water below the cap zone must not vote
    frame = ExtractedFrame(index=0, video_time_sec=EVENT_TIME, image_bgr=image)
    tracklet = Tracklet(1, [_observation(0, "Player")])

    evidence = TeamClassifier().classify(tracklet, {0: frame}, _spec())

    assert evidence.hsv_votes == {"tracked": 1}


# ------------------------------------------------------- bi-colored goalkeeper caps


def test_tracked_base_with_red_panels_is_our_goalkeeper() -> None:
    evidence = _classify_zone(["Player"] * 3, WHITE, panel=(0.3, CRIMSON))

    assert evidence.team_class is TeamClass.GOALKEEPER
    assert evidence.goalkeeper_evidence is True
    assert evidence.hsv_votes == {"tracked": 3}
    assert evidence.tracked_share == pytest.approx(1.0)


def test_detector_label_white_team_does_not_hide_red_goalkeeper_panels() -> None:
    evidence = _classify_zone(["White team"] * 3, WHITE, panel=(0.3, CRIMSON))

    assert evidence.team_class is TeamClass.GOALKEEPER
    assert evidence.goalkeeper_evidence is True


def test_opponent_base_with_red_panels_is_the_opponent_goalkeeper() -> None:
    evidence = _classify_zone(["Player"] * 3, BLUE, panel=(0.3, CRIMSON))

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.goalkeeper_evidence is True


def test_opponent_labeled_goalkeeper_stays_opponent() -> None:
    evidence = _classify(["Blue Goalkeeper"] * 3)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.goalkeeper_evidence is True


def test_solid_red_cap_is_goalkeeper_evidence_but_not_a_team_identity() -> None:
    evidence = _classify_zone(["Player"] * 3, CRIMSON)

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.goalkeeper_evidence is True
    assert evidence.hsv_votes == {"goalkeeper": 3}


def test_tiny_red_patch_below_the_panel_share_is_not_goalkeeper_evidence() -> None:
    evidence = _classify_zone(["Player"] * 3, WHITE, panel=(0.04, CRIMSON))

    assert evidence.goalkeeper_evidence is False
    assert evidence.team_class is TeamClass.TRACKED


def test_warm_skin_tones_are_not_goalkeeper_panels() -> None:
    evidence = _classify_zone(["Player"] * 3, WHITE, panel=(0.5, WARM_SKIN))

    assert evidence.goalkeeper_evidence is False
    assert evidence.team_class is TeamClass.TRACKED


def test_goalkeeper_color_equal_to_a_team_color_gives_no_panel_evidence() -> None:
    spec = _spec(tracked_color="red", goalkeeper_color="red")

    evidence = _classify_zone(["Player"] * 3, WHITE, panel=(0.3, CRIMSON), spec=spec)

    assert spec.goalkeeper_panel_color() is None
    assert evidence.goalkeeper_evidence is False


def test_goalkeeper_label_token_is_not_discounted_by_a_team_color_cap_vote() -> None:
    evidence = _classify_zone(["Goalkeeper"] * 3, DIM_WHITE_CAP)

    assert evidence.goalkeeper_evidence is True
    assert evidence.team_class is TeamClass.GOALKEEPER


# ------------------------------- asymmetric guard: thin HSV evidence vs explicit opponent label


def test_single_hsv_tracked_frame_does_not_overrule_an_explicit_opponent_label() -> None:
    evidence = _classify(["Blue team"], colors=[WHITE])

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.label_votes == {"opponent": 1}
    assert evidence.hsv_votes == {"tracked": 1}


def test_two_hsv_tracked_frames_do_overrule_an_explicit_opponent_label() -> None:
    evidence = _classify(["Blue team"] * 2, colors=[WHITE] * 2)

    assert evidence.team_class is TeamClass.TRACKED
    assert evidence.hsv_votes == {"tracked": 2}


def test_one_hsv_tracked_frame_next_to_an_opponent_label_on_other_frames_stays_unknown() -> None:
    labels = ["Blue team", "Player", "Player"]
    frames = {0: _frame(0, WHITE), 1: _frame(1, None), 2: _frame(2, None)}
    tracklet = Tracklet(1, [_observation(i, label) for i, label in enumerate(labels)])

    evidence = TeamClassifier().classify(tracklet, frames, _spec())

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.tracked_share == pytest.approx(0.65)


def test_many_opponent_labels_with_one_tracked_hsv_frame_are_unknown() -> None:
    labels = ["Blue team"] * 3
    frames = {0: _frame(0, WHITE), 1: _frame(1, None), 2: _frame(2, None)}
    tracklet = Tracklet(1, [_observation(i, label) for i, label in enumerate(labels)])

    evidence = TeamClassifier().classify(tracklet, frames, _spec())

    # Until #285 the labels excluded this player, although no cap of the opponent was seen.
    assert evidence.opponent_share >= OPPONENT_EXCLUSION_SHARE
    assert evidence.team_class is TeamClass.UNKNOWN


def test_guard_does_not_apply_when_the_detector_also_voted_tracked() -> None:
    evidence = _classify(["Blue team", "White team"], colors=[WHITE, WHITE])

    assert evidence.team_class is TeamClass.TRACKED


def test_hsv_opponent_still_overrules_a_tracked_label_even_for_a_single_frame() -> None:
    evidence = _classify(["White team"], colors=[BLUE])

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.confidence == pytest.approx(0.65)


def test_label_only_opponent_is_unaffected_by_the_guard() -> None:
    evidence = TeamClassifier().classify(_tracklet(["Blue team"]), None, _spec())

    assert evidence.team_class is TeamClass.OPPONENT


# ------------------------- goalkeeper role is separate from team identity (review finding)


def test_opponent_label_with_red_cap_color_stays_opponent() -> None:
    evidence = _classify_zone(["Blue team"] * 3, CRIMSON)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.goalkeeper_evidence is True
    assert evidence.confidence == pytest.approx(1.0)


def test_goalkeeper_votes_do_not_dilute_the_opponent_share() -> None:
    evidence = _classify(["Blue team", "Goalkeeper", "Goalkeeper"])

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.label_votes == {"opponent": 1, "goalkeeper": 2}


def test_generic_goalkeeper_label_alone_is_unknown_with_evidence() -> None:
    evidence = _classify(["Goalkeeper"] * 2)

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.goalkeeper_evidence is True


def test_goalkeeper_label_with_tracked_cap_color_is_our_goalkeeper() -> None:
    evidence = _classify_zone(["Goalkeeper"] * 3, DIM_WHITE_CAP)

    assert evidence.team_class is TeamClass.GOALKEEPER
    assert evidence.tracked_share == pytest.approx(1.0)


def test_tracked_goalkeeper_respects_the_thin_hsv_guard() -> None:
    evidence = _classify(["Blue Goalkeeper"], colors=[WHITE])

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.goalkeeper_evidence is True


# ------------------------------------------------ bidirectional color alias label matching


@pytest.mark.parametrize(
    ("hint", "label"),
    [
        ("blue", "Navy team"),
        ("navy", "Blue team"),
        ("navy", "Navy team"),
        ("dark blue", "Blue team"),
        ("blue", "Dark Blue Goalkeeper"),
        ("Blue", "navy-blue team"),
    ],
)
def test_opponent_hint_matches_labels_through_aliases_in_both_directions(hint, label) -> None:
    evidence = _classify([label] * 2, spec=_spec(opponent_color=hint))

    assert evidence.team_class is TeamClass.OPPONENT


def test_tracked_hint_aliases_apply_to_labels_too() -> None:
    evidence = _classify(["Navy team"] * 2, spec=_spec(tracked_color="blue", opponent_color="red"))

    assert evidence.team_class is TeamClass.TRACKED


def test_labels_without_a_recognized_color_still_do_not_match() -> None:
    evidence = _classify(["Referee", "Player", "Ball"], spec=_spec(opponent_color="navy"))

    assert evidence.team_class is TeamClass.UNKNOWN
    assert evidence.label_votes == {}


def test_unknown_hint_colors_keep_the_plain_substring_match() -> None:
    spec = _spec(tracked_color="teal", opponent_color="orange")

    assert _classify(["Teal team"] * 2, spec=spec).team_class is TeamClass.TRACKED
    assert _classify(["Orange team"] * 2, spec=spec).team_class is TeamClass.OPPONENT
    assert _classify(["Green team"] * 2, spec=spec).team_class is TeamClass.UNKNOWN


def test_colors_in_text_resolves_aliases_and_ignores_other_words() -> None:
    from video_analyzer.pass2.color_constants import colors_in_text

    assert colors_in_text("Navy team") == {"blue"}
    assert colors_in_text("White Goalkeeper, red cap") == {"white", "red"}
    assert colors_in_text("Referee") == frozenset()
    assert colors_in_text(None) == frozenset()


# --------------------------- blue caps that the detector calls white, seen by the guest (#285)


def _guest_spec(**overrides) -> TeamClassificationSpec:
    """The guest team is tracked: blue caps against white ones."""
    return _spec(tracked_color="blue", opponent_color="white", **overrides)


def _classify_sampled(caps, spec=None, labels=None) -> TeamEvidence:
    """Classify a tracklet that the detector calls white; ``None`` is a frame without a cap."""
    frames = {i: _frame(i, color) for i, color in enumerate(caps)}
    labels = labels or ["White team"] * len(caps)
    return TeamClassifier().classify(_tracklet(labels), frames, spec or _guest_spec())


@pytest.mark.parametrize(
    ("caps", "expected"),
    [
        pytest.param([BLUE, None, None, None], TeamClass.UNKNOWN, id="one blue cap"),
        pytest.param([BLUE, BLUE, None, None], TeamClass.TRACKED, id="two blue caps"),
        pytest.param([None, None], TeamClass.UNKNOWN, id="no cap color at all"),
        pytest.param([None], TeamClass.OPPONENT, id="a single sample proves nothing"),
        pytest.param([WHITE, None, None], TeamClass.OPPONENT, id="one white cap"),
        pytest.param([BLUE, WHITE, WHITE, WHITE], TeamClass.OPPONENT, id="mostly white caps"),
    ],
)
def test_a_blue_cap_that_the_detector_calls_white_is_not_excluded(caps, expected) -> None:
    evidence = _classify_sampled(caps, _guest_spec(vote=WaterPoloProfile().cap_color_vote_spec))

    assert evidence.team_class is expected
    assert evidence.label_votes == {"opponent": len(caps)}


@pytest.mark.parametrize("opponent", ["white", "White", "WHITE"])
def test_labels_alone_still_exclude_a_white_opponent_without_frames(opponent) -> None:
    spec = _spec(tracked_color="blue", opponent_color=opponent)

    evidence = TeamClassifier().classify(_tracklet(["White team"] * 4), None, spec)

    assert evidence.team_class is TeamClass.OPPONENT


@pytest.mark.parametrize("vote", [None, WaterPoloProfile().cap_color_vote_spec])
@pytest.mark.parametrize(
    ("side_px", "expected"),
    [
        pytest.param(2.0, TeamClass.OPPONENT, id="too small to sample"),
        pytest.param(40.0, TeamClass.UNKNOWN, id="sampled without a cap color"),
    ],
)
def test_only_sampled_caps_make_a_label_doubtful(side_px, expected, vote) -> None:
    cap_box = (80.0, 50.0, 80.0 + side_px, 50.0 + side_px)
    observations = [replace(_observation(i, "White team"), cap_bbox_xyxy=cap_box) for i in range(2)]
    frames = {i: _frame(i, None) for i in range(2)}

    evidence = TeamClassifier().classify(Tracklet(1, observations), frames, _guest_spec(vote=vote))

    assert evidence.team_class is expected
    assert (evidence.label_votes, evidence.hsv_votes) == ({"opponent": 2}, {})


def test_frames_that_were_not_extracted_do_not_make_a_label_doubtful() -> None:
    evidence = TeamClassifier().classify(_tracklet(["White team"] * 3), {}, _guest_spec())

    assert evidence.team_class is TeamClass.OPPONENT


def test_a_blue_label_still_excludes_a_player_whose_cap_was_not_seen() -> None:
    evidence = _classify_sampled([None] * 3, _spec(), ["Blue team"] * 3)

    assert evidence.team_class is TeamClass.OPPONENT


def test_a_real_white_opponent_in_every_frame_stays_excluded_for_the_guest() -> None:
    evidence = _classify_sampled([WHITE] * 4)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.confidence == pytest.approx(1.0)
