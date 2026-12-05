"""Tests for glare/water masking of the head-zone HSV vote and label down-weighting (#208)."""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from tests.support import make_context
from video_analyzer.media.ffmpeg_client import ExtractedFrame
from video_analyzer.pass2.cap_pixel_mask import local_water_reference, masked_zone_color_shares
from video_analyzer.pass2.team_classifier import (
    TeamClass,
    TeamClassificationSpec,
    TeamClassifier,
    TeamEvidence,
    observation_color_zone,
)
from video_analyzer.pass2.tracker import Tracklet, TrackletObservation
from video_analyzer.sport import DefaultProfile, WaterPoloProfile
from video_analyzer.sport.profile import (
    WATER_POLO_CAP_COLOR_VOTE_SPEC,
    WATER_POLO_WATER_MASK_SPEC,
)

FRAME_SIDE = 200
PLAYER_BOX = (50.0, 40.0, 150.0, 160.0)
# Color zone of PLAYER_BOX: middle 50% of the width, top 5%-50% of the height.
ZONE_X1, ZONE_Y1, ZONE_X2, ZONE_Y2 = 75, 46, 125, 100
EVENT_TIME = 10.0
OBSERVATIONS = 4
VOTE = WATER_POLO_CAP_COLOR_VOTE_SPEC
WATER_SPEC = WATER_POLO_WATER_MASK_SPEC


def _hsv_bgr(hue: int, sat: int, val: int) -> tuple[int, int, int]:
    pixel = cv2.cvtColor(np.uint8([[[hue, sat, val]]]), cv2.COLOR_HSV2BGR)[0, 0]
    return int(pixel[0]), int(pixel[1]), int(pixel[2])


# Rerun #1 colors (sunlit outdoor pool, 1080p).
POOL_WATER = _hsv_bgr(103, 70, 95)
WATER_RIPPLE = _hsv_bgr(103, 40, 120)  # inside the "white" range: S <= 55, V >= 105
SHADED_WATER = _hsv_bgr(104, 55, 72)  # inside the dark "navy" range: S 20-100, V 35-82
NAVY_CAP = _hsv_bgr(125, 90, 70)
WHITE_DIGIT = _hsv_bgr(20, 15, 200)
WHITE_CAP = _hsv_bgr(20, 15, 160)
GLARE = (255, 255, 255)
# Clip 1 colors (dim indoor pool, 4K), see color_constants.
CLIP1_WATER = _hsv_bgr(101, 105, 97)
CLIP1_NAVY_CAP = _hsv_bgr(106, 56, 76)


def _scene(water=POOL_WATER) -> np.ndarray:
    return np.full((FRAME_SIDE, FRAME_SIDE, 3), water, dtype=np.uint8)


def _blue_cap_with_digits_glare_and_ripples() -> np.ndarray:
    """Navy cap low in the zone, white digits and a glare spot on it, bright ripples above."""
    image = _scene()
    image[ZONE_Y1 : ZONE_Y1 + 24, ZONE_X1:ZONE_X2] = WATER_RIPPLE
    image[ZONE_Y1 + 24 : ZONE_Y2, ZONE_X1:ZONE_X2] = NAVY_CAP
    image[ZONE_Y1 + 30 : ZONE_Y1 + 38, ZONE_X1 + 15 : ZONE_X1 + 35] = WHITE_DIGIT
    image[ZONE_Y1 + 40 : ZONE_Y1 + 46, ZONE_X1 + 5 : ZONE_X1 + 20] = GLARE
    return image


def _white_cap_in_shaded_water() -> np.ndarray:
    """White cap low in the zone, with shaded water filling the rest of the zone."""
    image = _scene()
    image[ZONE_Y1 : ZONE_Y1 + 30, ZONE_X1:ZONE_X2] = SHADED_WATER
    image[ZONE_Y1 + 30 : ZONE_Y2, ZONE_X1:ZONE_X2] = WHITE_CAP
    return image


def _spec(masked: bool = True) -> TeamClassificationSpec:
    return TeamClassificationSpec(
        tracked_color="white",
        opponent_color="blue",
        goalkeeper_token="goalkeeper",
        goalkeeper_color="red",
        vote=VOTE if masked else None,
        water=WATER_SPEC if masked else None,
    )


def _classify(image: np.ndarray, labels: list[str], masked: bool = True) -> TeamEvidence:
    observations = [
        TrackletObservation(i, EVENT_TIME + 0.25 * i, PLAYER_BOX, 0.9, label)
        for i, label in enumerate(labels)
    ]
    frames = {
        i: ExtractedFrame(index=i, video_time_sec=EVENT_TIME + 0.25 * i, image_bgr=image.copy())
        for i in range(len(labels))
    }
    return TeamClassifier().classify(Tracklet(1, observations), frames, _spec(masked))


def _zone_shares(image: np.ndarray):
    zone = (ZONE_X1, ZONE_Y1, ZONE_X2, ZONE_Y2)
    return masked_zone_color_shares(image, zone, PLAYER_BOX, ["white", "blue"], VOTE, WATER_SPEC)


# ------------------------------------------------------------- acceptance: synthetic caps


def test_blue_cap_with_white_digits_glare_and_ripples_is_classified_as_opponent() -> None:
    evidence = _classify(_blue_cap_with_digits_glare_and_ripples(), ["White team"] * OBSERVATIONS)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.hsv_votes == {"opponent": OBSERVATIONS}
    assert evidence.down_weighted_label is TeamClass.TRACKED


def test_the_same_blue_cap_reads_as_tracked_without_masking() -> None:
    evidence = _classify(
        _blue_cap_with_digits_glare_and_ripples(), ["White team"] * OBSERVATIONS, masked=False
    )

    assert evidence.team_class is TeamClass.TRACKED
    assert evidence.hsv_votes == {"tracked": OBSERVATIONS}


def test_white_cap_in_shaded_water_stays_tracked() -> None:
    evidence = _classify(_white_cap_in_shaded_water(), ["White team"] * OBSERVATIONS)

    assert evidence.team_class is TeamClass.TRACKED
    assert evidence.hsv_votes == {"tracked": OBSERVATIONS}
    assert evidence.down_weighted_label is None


def test_shaded_water_excluded_the_white_cap_without_masking() -> None:
    evidence = _classify(_white_cap_in_shaded_water(), ["White team"] * OBSERVATIONS, masked=False)

    assert evidence.team_class is TeamClass.OPPONENT


def test_overexposed_white_cap_is_not_masked_as_glare() -> None:
    image = _scene()
    image[ZONE_Y1:ZONE_Y2, ZONE_X1:ZONE_X2] = GLARE

    evidence = _classify(image, ["Player"] * OBSERVATIONS)

    assert evidence.team_class is TeamClass.TRACKED
    assert evidence.specular_pixel_share == 0.0


def test_clip1_navy_cap_is_not_masked_as_its_darker_water() -> None:
    image = _scene(CLIP1_WATER)
    image[ZONE_Y1:ZONE_Y2, ZONE_X1:ZONE_X2] = CLIP1_NAVY_CAP

    evidence = _classify(image, ["White team"] * OBSERVATIONS)

    assert evidence.team_class is TeamClass.OPPONENT
    assert evidence.water_pixel_share == 0.0


# ------------------------------------------------------------------ masked pixel shares


def test_masked_shares_are_measured_over_the_kept_pixels() -> None:
    sample = _zone_shares(_blue_cap_with_digits_glare_and_ripples())

    assert sample is not None
    assert sample.shares["blue"] > sample.shares["white"]
    assert sample.specular_share == pytest.approx(90 / 2700)
    assert sample.water_share == pytest.approx(1200 / 2700)


def test_a_zone_left_almost_empty_by_the_masks_does_not_vote() -> None:
    image = _scene()
    image[ZONE_Y1:ZONE_Y2, ZONE_X1:ZONE_X2] = WATER_RIPPLE

    sample = _zone_shares(image)

    assert sample is not None
    assert sample.shares == {}
    assert sample.water_share == pytest.approx(1.0)


def test_an_off_frame_zone_has_no_sample() -> None:
    sample = masked_zone_color_shares(
        _scene(), (250.0, 250.0, 300.0, 300.0), PLAYER_BOX, ["white"], VOTE, WATER_SPEC
    )

    assert sample is None


def test_masked_shares_are_recorded_in_the_debug_evidence() -> None:
    evidence = _classify(_blue_cap_with_digits_glare_and_ripples(), ["White team"] * OBSERVATIONS)

    payload = evidence.to_debug_dict()

    assert payload["maskedPixelShares"] == {
        "specular": round(90 / 2700, 4),
        "water": round(1200 / 2700, 4),
    }
    assert payload["downWeightedLabel"] == "tracked"


def test_plain_vote_reports_no_masked_shares() -> None:
    evidence = _classify(_white_cap_in_shaded_water(), ["Player"] * 2, masked=False)

    assert evidence.to_debug_dict()["maskedPixelShares"] == {"specular": 0.0, "water": 0.0}


# --------------------------------------------------------------- local water reference


def test_local_water_reference_is_the_median_ring_water_color() -> None:
    reference = local_water_reference(_scene(), PLAYER_BOX, VOTE, WATER_SPEC)

    assert reference == (103, 70, 95)


def test_no_water_reference_without_a_water_spec() -> None:
    assert local_water_reference(_scene(), PLAYER_BOX, VOTE, None) is None


def test_no_water_reference_when_the_ring_is_not_water() -> None:
    deck = np.full((FRAME_SIDE, FRAME_SIDE, 3), (120, 120, 120), dtype=np.uint8)

    assert local_water_reference(deck, PLAYER_BOX, VOTE, WATER_SPEC) is None


def test_no_water_reference_for_a_box_outside_the_frame() -> None:
    far_box = (500.0, 500.0, 600.0, 600.0)

    assert local_water_reference(_scene(), far_box, VOTE, WATER_SPEC) is None


def test_without_a_water_spec_only_glare_is_masked() -> None:
    image = _blue_cap_with_digits_glare_and_ripples()
    zone = (ZONE_X1, ZONE_Y1, ZONE_X2, ZONE_Y2)

    sample = masked_zone_color_shares(image, zone, PLAYER_BOX, ["white", "blue"], VOTE, None)

    assert sample is not None
    assert sample.water_share == 0.0
    assert sample.specular_share == pytest.approx(90 / 2700)


# ------------------------------------------------------------------ label down-weighting


def test_weak_hsv_evidence_does_not_down_weight_labels() -> None:
    image = _scene()
    image[ZONE_Y1:ZONE_Y2, ZONE_X1:ZONE_X2] = NAVY_CAP
    observations = [
        TrackletObservation(i, EVENT_TIME + 0.25 * i, PLAYER_BOX, 0.9, "White team")
        for i in range(3)
    ]
    frames = {0: ExtractedFrame(index=0, video_time_sec=EVENT_TIME, image_bgr=image)}

    evidence = TeamClassifier().classify(Tracklet(1, observations), frames, _spec())

    assert evidence.hsv_votes == {"opponent": 1}
    assert evidence.down_weighted_label is None
    assert evidence.team_class is TeamClass.TRACKED


def test_split_hsv_evidence_does_not_down_weight_labels() -> None:
    blue = _blue_cap_with_digits_glare_and_ripples()
    white = _white_cap_in_shaded_water()
    observations = [
        TrackletObservation(i, EVENT_TIME + 0.25 * i, PLAYER_BOX, 0.9, "White team")
        for i in range(4)
    ]
    frames = {
        i: ExtractedFrame(index=i, video_time_sec=EVENT_TIME + 0.25 * i, image_bgr=image)
        for i, image in enumerate([blue, blue, white, white])
    }

    evidence = TeamClassifier().classify(Tracklet(1, observations), frames, _spec())

    assert evidence.hsv_votes == {"opponent": 2, "tracked": 2}
    assert evidence.down_weighted_label is None


def test_strong_tracked_hsv_evidence_down_weights_opponent_labels() -> None:
    evidence = _classify(_white_cap_in_shaded_water(), ["Blue team"] * OBSERVATIONS)

    assert evidence.down_weighted_label is TeamClass.OPPONENT
    assert evidence.team_class is TeamClass.TRACKED


# ---------------------------------------------------------------------- sport profiles


def test_water_polo_profile_enables_masking_and_the_default_profile_does_not() -> None:
    water_polo = TeamClassificationSpec.from_context(make_context(profile=WaterPoloProfile()))
    neutral = TeamClassificationSpec.from_context(make_context(profile=DefaultProfile()))

    assert water_polo.vote is WATER_POLO_CAP_COLOR_VOTE_SPEC
    assert water_polo.water is WATER_POLO_WATER_MASK_SPEC
    assert neutral.vote is None
    assert neutral.water is None


def test_color_zone_of_the_test_box_matches_the_scene_layout() -> None:
    observation = TrackletObservation(0, EVENT_TIME, PLAYER_BOX, 0.9, "Player")

    zone = observation_color_zone(observation, _spec().geometry)

    assert tuple(round(v) for v in zone) == (ZONE_X1, ZONE_Y1, ZONE_X2, ZONE_Y2)
