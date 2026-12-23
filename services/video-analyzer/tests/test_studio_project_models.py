"""Match Studio project schemas and the review-time to source-time mapping (#277)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from tests.protocol_support import lineup_id, studio_payload
from tests.studio_support import (
    create_request,
    make_clip,
    make_segment,
    make_segment_map,
    parsed_protocol,
)
from video_analyzer.studio.errors import StudioTimeRangeError
from video_analyzer.studio.project_models import (
    StudioProjectPatchRequest,
    StudioSegmentMap,
    StudioStitchState,
)

HOME_GOALKEEPER = lineup_id(1, 1)
GUEST_GOALKEEPER = lineup_id(2, 1)
HOME_CAPTAIN = lineup_id(1, 7)
GUEST_CAPTAIN = lineup_id(2, 7)


# --------------------------------------------------------------------- team mode


@pytest.mark.parametrize(
    ("lineups", "requested", "expected"),
    [
        ({}, {}, ("dual_team", None)),
        ({}, {"mode": "dual_team"}, ("dual_team", None)),
        ({}, {"single_team_side": "guest"}, ("single_team", "guest")),
        ({}, {"mode": "single_team", "single_team_side": "home"}, ("single_team", "home")),
        ({"guestLineup": []}, {}, ("single_team", "home")),
        ({"homeLineup": []}, {}, ("single_team", "guest")),
        ({"homeLineup": []}, {"mode": "single_team"}, ("single_team", "guest")),
    ],
)
def test_omitted_team_mode_is_derived_from_the_lineups(
    lineups: dict[str, Any], requested: dict[str, Any], expected: tuple[str, str | None]
) -> None:
    request = create_request(studio_snapshot=studio_payload(**lineups), **requested)

    team_mode = (request.mode, request.single_team_side)
    assert team_mode == expected


@pytest.mark.parametrize(
    ("lineups", "requested", "message"),
    [
        ({"homeLineup": [], "guestLineup": []}, {}, "lineup of at least one team"),
        ({"guestLineup": []}, {"mode": "dual_team"}, "lineups of both teams"),
        ({}, {"mode": "dual_team", "single_team_side": "home"}, "only allowed in single_team"),
        ({}, {"mode": "single_team"}, "singleTeamSide is required"),
        ({"guestLineup": []}, {"single_team_side": "guest"}, "that team has no lineup"),
    ],
)
def test_team_mode_must_fit_the_lineups(
    lineups: dict[str, Any], requested: dict[str, Any], message: str
) -> None:
    snapshot = studio_payload(**lineups)

    with pytest.raises(ValidationError, match=message):
        create_request(studio_snapshot=snapshot, **requested)


# --------------------------------------------------------------------- content


def test_clips_are_sorted_by_period_and_order() -> None:
    clips = [make_clip("c", 3, 1), make_clip("d", 4), make_clip("b", 3, 0), make_clip("a", 1)]

    request = create_request(clips)

    assert [clip.local_path for clip in request.period_clips] == ["a", "b", "c", "d"]


def _twice_the_same_id() -> dict[str, Any]:
    clip_id = uuid4()
    return {
        "period_clips": [make_clip("a", 1, clip_id=clip_id), make_clip("b", 2, clip_id=clip_id)]
    }


@pytest.mark.parametrize(
    ("values", "message"),
    [
        (_twice_the_same_id(), "unique clipId"),
        ({"period_clips": [make_clip("a", 3, 1), make_clip("b", 3, 1)]}, "periodNumber, orderIn"),
        ({"period_clips": [{"periodNumber": 0, "orderInPeriod": 0, "localPath": "a"}]}, "period"),
        ({"period_clips": [{"periodNumber": 1, "orderInPeriod": 0, "localPath": " "}]}, "blank"),
        ({"goalkeepers_by_period": {"0": {}}}, "must be period numbers"),
        ({"goalkeepers_by_period": {"first": {}}}, "must be period numbers"),
        ({"goalkeepers_by_period": {"1.0": {}}}, "must be period numbers"),
        # A digit of another script is not a period number either.
        ({"goalkeepers_by_period": {"1\u0662": {}}}, "must be period numbers"),
        (
            {"goalkeepers_by_period": {"2": {"homeGoalkeeperLineupId": str(GUEST_GOALKEEPER)}}},
            "is not in the home lineup",
        ),
        (
            {"goalkeepers_by_period": {"2": {"guestGoalkeeperLineupId": str(uuid4())}}},
            "is not in the guest lineup",
        ),
        ({"home_captain_lineup_id": GUEST_CAPTAIN}, "homeCaptainLineupId: .* the home lineup"),
        ({"guest_captain_lineup_id": HOME_CAPTAIN}, "guestCaptainLineupId: .* the guest lineup"),
        ({"unknown_field": 1}, "Extra inputs are not permitted"),
    ],
)
def test_inconsistent_project_content_is_rejected(values: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        create_request(**values)


def test_goalkeepers_of_both_lineups_are_accepted() -> None:
    goalkeepers = {
        "1": {"homeGoalkeeperLineupId": str(HOME_GOALKEEPER)},
        "12": {
            "homeGoalkeeperLineupId": str(HOME_GOALKEEPER),
            "guestGoalkeeperLineupId": str(GUEST_GOALKEEPER),
        },
    }

    request = create_request(goalkeepers_by_period=goalkeepers)

    assert request.goalkeepers_by_period["1"].guest_goalkeeper_lineup_id is None
    assert request.goalkeepers_by_period["12"].guest_goalkeeper_lineup_id == GUEST_GOALKEEPER


def test_captains_are_players_of_their_own_team() -> None:
    request = create_request(
        home_captain_lineup_id=HOME_CAPTAIN, guest_captain_lineup_id=GUEST_CAPTAIN
    )

    assert request.home_captain_lineup_id == HOME_CAPTAIN
    assert request.guest_captain_lineup_id == GUEST_CAPTAIN


def test_snapshot_must_come_from_the_system_catalog() -> None:
    snapshot = studio_payload()
    snapshot["sport"] = snapshot["sport"] | {"id": str(uuid4())}

    with pytest.raises(ValidationError):
        create_request(studio_snapshot=snapshot)


def test_protocol_must_belong_to_the_match() -> None:
    protocol = parsed_protocol()
    foreign = protocol.model_copy(update={"match_id": uuid4()})

    assert create_request(protocol=protocol).protocol == protocol
    with pytest.raises(ValidationError, match="does not belong to the match"):
        create_request(protocol=foreign)


def test_patch_request_knows_which_fields_were_sent() -> None:
    patch = StudioProjectPatchRequest.model_validate({"notes": None, "periodClips": []})

    assert patch.model_fields_set == {"notes", "period_clips"}
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        StudioProjectPatchRequest.model_validate({"stitchState": {"status": "completed"}})


@pytest.mark.parametrize(
    ("status", "is_active"),
    [
        ("not_started", False),
        ("queued", True),
        ("processing", True),
        ("completed", False),
        ("failed", False),
        ("cancelled", False),
    ],
)
def test_only_queued_and_processing_stitches_are_active(status: str, is_active: bool) -> None:
    assert StudioStitchState.model_validate({"status": status}).is_active is is_active


# --------------------------------------------------------------------- segment map


@pytest.fixture
def segment_map() -> StudioSegmentMap:
    """Period 2 is missing and period 3 was recorded in two parts."""
    first, part_1, part_2 = make_clip("p1", 1), make_clip("p3-1", 3, 0), make_clip("p3-2", 3, 1)
    return make_segment_map(
        make_segment(first, 0.0, 10.0, index=0),
        make_segment(part_1, 10.0, 12.5, index=1),
        make_segment(part_2, 12.5, 20.0, index=2),
    )


@pytest.mark.parametrize(
    ("video_time", "source", "offset"),
    [
        (0.0, "p1", 0.0),
        (4.25, "p1", 4.25),
        # Inside the last review frame the offset stays at the start of that frame.
        (9.999, "p1", 10.0 - 1 / 30),
        # A border belongs to the later clip.
        (10.0, "p3-1", 0.0),
        (12.0, "p3-1", 2.0),
        (12.5, "p3-2", 0.0),
        (19.0, "p3-2", 6.5),
        (20.0, "p3-2", 7.5 - 1 / 30),
    ],
)
def test_review_time_resolves_to_clip_and_offset(
    segment_map: StudioSegmentMap, video_time: float, source: str, offset: float
) -> None:
    segment, source_offset = segment_map.resolve(video_time)

    assert segment.source_path == source
    assert source_offset == pytest.approx(offset)


@pytest.mark.parametrize("video_time", [-0.001, 20.001, float("nan"), float("inf")])
def test_time_outside_the_review_video_is_rejected(
    segment_map: StudioSegmentMap, video_time: float
) -> None:
    with pytest.raises(StudioTimeRangeError, match="between 0 and 20.000"):
        segment_map.resolve(video_time)


def test_clip_shorter_than_a_review_frame_resolves_to_its_start() -> None:
    tiny = make_segment_map(make_segment(make_clip("tiny"), 0.0, 0.02))

    assert tiny.resolve(0.02)[1] == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"stitched_end_sec": 1.0, "stitched_start_sec": 1.0}, "greater than stitchedStartSec"),
        ({"content_box_normalized": (0.5, 0.0, 0.5, 1.0)}, "non-empty box"),
        ({"content_box_normalized": (0.0, 0.0, 1.0, 1.1)}, "non-empty box"),
    ],
)
def test_impossible_segments_are_rejected(values: dict[str, Any], message: str) -> None:
    clip = make_clip("a")

    with pytest.raises(ValidationError, match=message):
        make_segment(clip, 0.0, 10.0, **values)


def test_schemas_use_camel_case_like_the_dotnet_api(segment_map: StudioSegmentMap) -> None:
    payload = segment_map.model_dump(mode="json", by_alias=True)

    assert set(payload) == {
        "totalDurationSec",
        "reviewWidth",
        "reviewHeight",
        "reviewFps",
        "segments",
    }
    assert set(payload["segments"][0]) == {
        "segmentIndex",
        "clipId",
        "periodNumber",
        "orderInPeriod",
        "sourcePath",
        "sourceDurationSec",
        "sourceWidth",
        "sourceHeight",
        "sourceFps",
        "sourceVideoStreamIndex",
        "sourceColorTransfer",
        "stitchedStartSec",
        "stitchedEndSec",
        "contentBoxNormalized",
    }
    assert UUID(payload["segments"][0]["clipId"]) == segment_map.segments[0].clip_id
    assert StudioSegmentMap.model_validate(payload) == segment_map
