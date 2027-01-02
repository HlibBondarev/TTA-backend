"""Instant re-attribution of stored drafts, with and without a rescan of the crops (#279)."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import cv2
import pytest
from pydantic import ValidationError

from tests.protocol_support import lineup_id, studio_payload
from tests.studio_analysis_support import (
    GEMINI_KEY,
    OTHER_BOX,
    FakeAnalysisFFmpeg,
    FakeCapResolver,
    FakeDetector,
    FakeVision,
    app_settings,
    film,
    open_play_vision,
    period_map,
    presence,
    protocol_of,
    recordings_of,
    seen,
    vision_of,
)
from tests.studio_support import OtherThread
from tests.studio_workspace import FakeStudio
from video_analyzer.gemini.resilience import BreakerReason, GeminiCallBlockedError
from video_analyzer.pass2.cap_resolver import CapResolutionError
from video_analyzer.pass2.crop_selector import read_contact_sheet
from video_analyzer.schemas.draft import DraftPlayerPresence, GeminiTokenUsage
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.studio.attribution import StudioAttributor
from video_analyzer.studio.crop_rescan import CropSheetRescan, build_cap_resolver
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioDraftEvent,
    StudioEventEvidence,
    StudioReattributeRequest,
)
from video_analyzer.studio.errors import (
    StudioDraftNotFoundError,
    StudioDraftOutdatedError,
    StudioProjectBusyError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_files import evidence_name
from video_analyzer.studio.project_models import (
    StudioPeriodGoalkeepers,
    StudioProject,
    StudioProjectPatchRequest,
)

END_SEC = 600.0
SIX_WITHOUT_SEVEN = (1, 2, 3, 4, 5, 6)


def water(*numbers: int, side_digit: int = 1) -> list[DraftPlayerPresence]:
    """Put players of one team in the water for the whole first period."""
    return [presence(lineup_id(side_digit, number), 0.0, END_SEC) for number in numbers]


def only(draft: StudioAnalysisDraft, definition_id: UUID, side: str = "home") -> StudioDraftEvent:
    (event,) = (
        event
        for event in draft.events
        if event.event_definition_id == definition_id and event.team_side == side
    )
    return event


def candidate_caps(event: StudioDraftEvent) -> set[int]:
    return {candidate.cap_number for candidate in event.candidate_lineup_ids}


def evidence_of(studio: FakeStudio, project_id: UUID, event_id: UUID) -> StudioEventEvidence:
    _, evidence = studio.analyses.draft_with_evidence(project_id)
    return next(item for item in evidence.events if item.event_id == event_id)


@contextmanager
def without_video() -> Iterator[None]:
    """Fail as soon as anything starts a program, opens a video or looks for players."""

    def refuse(*args: Any, **_: Any) -> None:
        raise AssertionError(f"A re-attribution must not touch a video: {args}")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess.Popen, "__init__", refuse)
        patch.setattr(cv2, "VideoCapture", refuse)
        patch.setattr(FakeDetector, "detect", refuse)
        patch.setattr(FakeVision, "analyze", refuse)
        for name in ("probe", "create_pass1_chunks", "extract_window_frames"):
            patch.setattr(FakeAnalysisFFmpeg, name, refuse)
        yield


class Analysed:
    """A project with a finished analysis."""

    def __init__(self, studio: FakeStudio, project_id: UUID) -> None:
        self.studio = studio
        self.project_id = project_id
        self.draft = studio.analyses.draft(project_id)
        self.first_calls = len(studio.resolver.calls)

    def reattribute(self, **values: Any) -> StudioAnalysisDraft:
        """Attribute the draft again; this fails if it touches a video."""
        request = StudioReattributeRequest(**values)
        with without_video():
            return self.studio.manager.reattribute(self.project_id, request)

    @property
    def new_calls(self) -> list[dict[str, Any]]:
        return self.studio.resolver.calls[self.first_calls :]


@pytest.fixture
def open_play(analysed_studio: tuple[FakeStudio, UUID]) -> Analysed:
    """One steal of home #7 at 100 s and one of guest #5 at 130 s, without a protocol."""
    return Analysed(*analysed_studio)


ROWS = [
    (1, "7:10", "white", 2, "Г"),
    (1, "5:00", "blue", 7, "В"),
    (1, "3:20", "white", None, "ТА"),
]


@pytest.fixture
def with_protocol(tmp_path: Path) -> Iterator[Analysed]:
    """A goal of home #2, an exclusion of guest #7 and a home timeout, all in the protocol."""
    filmed = film(ROWS, lead_sec=6.0)
    studio = FakeStudio(tmp_path / "projects", vision_of(filmed))
    project_id = studio.add_project(
        period_map(*recordings_of(filmed), folder="X:/missing"), protocol=protocol_of(ROWS)
    )
    studio.analyze(project_id)
    yield Analysed(studio, project_id)
    studio.manager.shutdown()


# --------------------------------------------------------------------- the stored readings


def test_a_player_on_the_bench_loses_the_event_and_gets_it_back(open_play: Analysed) -> None:
    before = only(open_play.draft, wp.STEAL)

    benched = only(open_play.reattribute(presences=water(*SIX_WITHOUT_SEVEN)), wp.STEAL)
    restored = only(open_play.reattribute(presences=water(2, 3, 4, 5, 6, 7, 13)), wp.STEAL)

    assert before.match_lineup_id == lineup_id(1, 7)
    assert benched.match_lineup_id is None
    assert benched.needs_review
    assert candidate_caps(benched) <= set(SIX_WITHOUT_SEVEN)
    assert restored.match_lineup_id == lineup_id(1, 7)
    assert not restored.needs_review
    assert open_play.new_calls == []


def test_every_reattribution_saves_the_project_and_a_new_revision(open_play: Analysed) -> None:
    presences = water(*SIX_WITHOUT_SEVEN)

    first = open_play.reattribute(presences=presences)
    second = open_play.reattribute()

    assert (first.revision, second.revision) == (2, 3)
    assert first.draft_id == second.draft_id == open_play.draft.draft_id
    assert second.created_at == open_play.draft.created_at
    assert second.updated_at > first.updated_at > open_play.draft.updated_at
    assert open_play.studio.analyses.draft(open_play.project_id) == second
    project = open_play.studio.store.get(open_play.project_id)
    assert project.presences == presences
    # Without new presences the stored ones apply.
    assert only(second, wp.STEAL).match_lineup_id is None
    assert [event.id for event in second.events] == [event.id for event in open_play.draft.events]


def test_the_diagnostics_follow_the_attribution(open_play: Analysed) -> None:
    foreign = presence(UUID(int=1), 0.0, END_SEC)

    draft = open_play.reattribute(presences=[*water(*SIX_WITHOUT_SEVEN), foreign])

    assert open_play.draft.diagnostics.resolved_actor_count == 2
    assert draft.diagnostics.resolved_actor_count == 1
    assert draft.diagnostics.unresolved_actor_count == 1
    assert "neither lineup" in draft.diagnostics.attribution_warnings[0]
    assert draft.diagnostics.warnings == open_play.draft.diagnostics.warnings
    assert draft.diagnostics.gemini_usage == open_play.draft.diagnostics.gemini_usage
    assert open_play.reattribute(presences=[]).diagnostics.attribution_warnings == []


def test_players_and_times_of_the_protocol_are_never_changed(with_protocol: Analysed) -> None:
    before = with_protocol.draft
    everybody_else = [
        presence(lineup_id(1, number), 0.0, 2000.0) for number in (1, 3, 4, 5, 6, 7, 8)
    ]

    after = with_protocol.reattribute(presences=everybody_else)

    goal = only(after, wp.GOAL)
    assert goal.match_lineup_id == lineup_id(1, 2)
    (warning,) = after.off_camera_substitution_warnings
    assert before.off_camera_substitution_warnings == []
    assert (warning.event_id, warning.match_lineup_id) == (goal.id, lineup_id(1, 2))
    assert (warning.reason, warning.action_code, warning.cap_number) == ("ON_BENCH", "Г", 2)
    for old, new in zip(before.events, after.events, strict=True):
        assert (new.normalized_match_time_sec, new.is_normalized_time_locked) == (
            old.normalized_match_time_sec,
            old.is_normalized_time_locked,
        )
        assert (new.video_time_sec, new.event_timestamp) == (
            old.video_time_sec,
            old.event_timestamp,
        )


def test_goalkeepers_and_captains_apply_at_once(with_protocol: Analysed) -> None:
    second_keepers = StudioPeriodGoalkeepers(
        home_goalkeeper_lineup_id=lineup_id(1, 13), guest_goalkeeper_lineup_id=lineup_id(2, 13)
    )
    without_keeper = [
        presence(lineup_id(1, number), 0.0, 2000.0) for number in (2, 3, 4, 5, 6, 7, 8)
    ]

    keepers = with_protocol.reattribute(goalkeepers_by_period={"1": second_keepers})
    captain = with_protocol.reattribute(
        presences=without_keeper, home_captain_lineup_id=lineup_id(1, 6)
    )
    nobody = with_protocol.reattribute(home_captain_lineup_id=None)

    assert only(keepers, wp.GOAL_CONCEDED, "guest").match_lineup_id == lineup_id(2, 13)
    assert only(keepers, wp.TIMEOUT).match_lineup_id == lineup_id(1, 13)
    assert only(captain, wp.TIMEOUT).match_lineup_id == lineup_id(1, 6)
    assert only(nobody, wp.TIMEOUT).match_lineup_id == lineup_id(1, 2)
    project = with_protocol.studio.store.get(with_protocol.project_id)
    assert project.goalkeepers_by_period == {"1": second_keepers}
    assert project.home_captain_lineup_id is None


def test_a_whole_match_is_updated_at_once(open_play: Analysed) -> None:
    analyses, project_id = open_play.studio.analyses, open_play.project_id
    draft, evidence = analyses.draft_with_evidence(project_id)
    events, known = [], []
    for index in range(160):
        event = draft.events[index % 2].model_copy(
            update={"id": uuid4(), "video_time_sec": 10.0 + 3.0 * index}
        )
        events.append(event)
        known.append(evidence.events[index % 2].model_copy(update={"event_id": event.id}))
    draft.events, evidence.events = events, known
    analyses.save_revision(draft, evidence, open_play.studio.store.get(project_id))
    everybody = [
        presence(lineup_id(side, number), 40.0 * part, 40.0 * (part + 1))
        for side in (1, 2)
        for number in range(1, 15)
        for part in range(15)
        if (number + part) % 2
    ]

    durations = []
    for _ in range(5):
        started = time.perf_counter()
        updated = open_play.reattribute(presences=everybody)
        durations.append(time.perf_counter() - started)

    assert len({event.match_lineup_id for event in updated.events}) == 3
    # It takes less than 0.2 s on a laptop at full speed. The limit leaves room for a busy or
    # throttled computer, but not for opening a video or asking a model.
    assert min(durations) < 2.0


# --------------------------------------------------------------------- reading the sheets again


def test_a_rescan_only_reads_the_open_events(open_play: Analysed) -> None:
    resolver = open_play.studio.resolver
    resolver.caps["white"] = 4
    event = only(open_play.draft, wp.STEAL)
    sheet = open_play.studio.analyses.crop_sheet(open_play.project_id, event.id).read_bytes()

    draft = open_play.reattribute(
        presences=[*water(*SIX_WITHOUT_SEVEN), *water(1, 2, 3, 4, 5, 6, 7, side_digit=2)],
        rescan_unresolved_crops=True,
    )

    (call,) = open_play.new_calls
    assert call["sheet"] == sheet
    assert call["color"] == "white"
    # Cap 1 is a goalkeeper, who never steals the ball in the field.
    assert call["allowed"] == [2, 3, 4, 5, 6]
    assert only(draft, wp.STEAL).match_lineup_id == lineup_id(1, 4)
    assert only(draft, wp.STEAL, "guest").match_lineup_id == lineup_id(2, 5)
    usage = draft.diagnostics.gemini_usage
    assert usage.pass2.usage.call_count == 3
    assert usage.pass1 == open_play.draft.diagnostics.gemini_usage.pass1
    assert usage.total.call_count == open_play.draft.diagnostics.gemini_usage.total.call_count + 1


def _rescan_steal(open_play: Analysed, *numbers: int) -> StudioAnalysisDraft:
    return open_play.reattribute(presences=water(*numbers), rescan_unresolved_crops=True)


def test_a_sheet_is_not_read_twice_by_the_same_model(open_play: Analysed) -> None:
    open_play.studio.resolver.caps["white"] = None  # The event stays open.

    first = _rescan_steal(open_play, *SIX_WITHOUT_SEVEN)
    again = _rescan_steal(open_play, *SIX_WITHOUT_SEVEN)
    fewer = _rescan_steal(open_play, 2, 3, 4)

    assert len(open_play.new_calls) == 1
    counts = [draft.diagnostics.rescanned_crop_count for draft in (first, again, fewer)]
    assert counts == [1, 0, 0]
    assert again.diagnostics.pass2_runs == first.diagnostics.pass2_runs
    steal = only(first, wp.STEAL)
    evidence = evidence_of(open_play.studio, open_play.project_id, steal.id)
    assert evidence.rescan is not None
    assert evidence.rescan.model_name == "gemini-3.8-flash"


def test_a_new_player_in_the_water_is_worth_another_look(open_play: Analysed) -> None:
    open_play.studio.resolver.caps["white"] = None
    _rescan_steal(open_play, 2, 3, 4)

    draft = _rescan_steal(open_play, 2, 3, 4, 5)

    assert [call["allowed"] for call in open_play.new_calls] == [[2, 3, 4], [2, 3, 4, 5]]
    assert draft.diagnostics.rescanned_crop_count == 1


@pytest.mark.parametrize(
    ("stored_model", "is_read_again"),
    [(None, True), ("another-model", True), ("models/Gemini-3.8-Flash", False)],
)
def test_only_an_answer_of_the_configured_model_counts(
    open_play: Analysed, stored_model: str | None, is_read_again: bool
) -> None:
    open_play.studio.resolver.caps["white"] = None
    draft = _rescan_steal(open_play, *SIX_WITHOUT_SEVEN)
    _, evidence = open_play.studio.analyses.draft_with_evidence(open_play.project_id)
    for item in evidence.events:
        if item.rescan is not None:
            item.rescan.model_name = stored_model
    project = open_play.studio.store.get(open_play.project_id)
    open_play.studio.analyses.save_revision(draft, evidence, attributed=project)

    _rescan_steal(open_play, *SIX_WITHOUT_SEVEN)

    assert len(open_play.new_calls) == (2 if is_read_again else 1)


def test_a_local_ocr_is_named_by_its_provider(open_play: Analysed) -> None:
    studio = open_play.studio
    studio.settings = app_settings(cap_resolver_provider="local_ocr")
    studio.manager.shutdown()
    studio.manager = studio.build_manager(studio.analyses)

    draft = _rescan_steal(open_play, *SIX_WITHOUT_SEVEN)

    evidence = evidence_of(studio, open_play.project_id, only(draft, wp.STEAL).id)
    assert evidence.rescan is not None
    assert evidence.rescan.model_name == "local_ocr"


def test_the_rescan_counter_only_tells_about_the_last_reattribution(open_play: Analysed) -> None:
    assert open_play.draft.diagnostics.rescanned_crop_count == 0
    assert _rescan_steal(open_play, *SIX_WITHOUT_SEVEN).diagnostics.rescanned_crop_count == 1

    plain = open_play.reattribute()

    assert plain.diagnostics.rescanned_crop_count == 0
    assert plain.model_dump(by_alias=True)["diagnostics"]["rescannedCropCount"] == 0


def test_every_rescan_keeps_the_price_of_its_own_model(open_play: Analysed) -> None:
    studio = open_play.studio
    analysis = open_play.draft.diagnostics
    studio.resolver.caps["white"] = None  # The event stays open, so it is read again each time.
    presences = water(*SIX_WITHOUT_SEVEN)

    def rescan_with(model: str, input_price: float, output_price: float) -> StudioAnalysisDraft:
        prices = {model: {"input": input_price, "output": output_price}}
        studio.settings = app_settings(
            gemini_pass2_model=model, gemini_model_pricing_usd_per_1m=prices
        )
        studio.manager.shutdown()
        studio.manager = studio.build_manager(studio.analyses)
        return open_play.reattribute(presences=presences, rescan_unresolved_crops=True)

    rescan_with("expensive-model", 100.0, 1000.0)
    diagnostics = rescan_with("cheap-model", 10.0, 200.0).diagnostics

    # Every call has 500 tokens of input and 20 of output.
    runs = diagnostics.pass2_runs
    assert [(run.model, run.usage.call_count) for run in runs] == [
        (analysis.gemini_usage.pass2.model, 2),
        ("expensive-model", 1),
        ("cheap-model", 1),
    ]
    assert runs[0] == analysis.gemini_usage.pass2
    costs = [run.estimated_cost.total_cost_usd for run in runs if run.estimated_cost is not None]
    assert costs[1:] == pytest.approx([0.05 + 0.02, 0.005 + 0.004])
    usage, before = diagnostics.gemini_usage, analysis.gemini_usage
    assert (usage.pass2.model, usage.pass2.usage.call_count) == ("cheap-model", 4)
    assert usage.pass2.estimated_cost is not None
    assert usage.pass2.estimated_cost.total_cost_usd == pytest.approx(sum(costs))
    assert usage.pass1 == before.pass1
    assert usage.estimated_cost is not None
    assert before.estimated_cost is not None
    assert before.estimated_cost.total_cost_usd is not None
    assert usage.estimated_cost.total_cost_usd == pytest.approx(
        before.estimated_cost.total_cost_usd + sum(costs[1:])
    )


def test_a_corrected_presence_restores_the_first_reading(open_play: Analysed) -> None:
    open_play.studio.resolver.caps["white"] = 4
    event = only(open_play.draft, wp.STEAL)
    open_play.reattribute(presences=water(*SIX_WITHOUT_SEVEN), rescan_unresolved_crops=True)
    evidence = evidence_of(open_play.studio, open_play.project_id, event.id)

    fewer = only(open_play.reattribute(presences=water(1, 3, 4, 5, 6)), wp.STEAL)
    corrected = only(open_play.reattribute(presences=water(2, 3, 4, 5, 6, 7, 13)), wp.STEAL)

    assert evidence.raw_response["consensus_cap_number"] == 7
    assert evidence.rescan is not None
    assert evidence.rescan.allowed_caps == [2, 3, 4, 5, 6]
    assert evidence.rescan.raw_response["consensus_cap_number"] == 4
    # The second reading could choose from all of these caps, but not from cap 7.
    assert fewer.match_lineup_id == lineup_id(1, 4)
    assert corrected.match_lineup_id == lineup_id(1, 7)


def test_nothing_is_read_again_when_every_cap_is_known(open_play: Analysed) -> None:
    draft = open_play.reattribute(rescan_unresolved_crops=True)

    assert open_play.new_calls == []
    assert draft.diagnostics.gemini_usage == open_play.draft.diagnostics.gemini_usage


def test_events_of_the_protocol_are_never_read_again(with_protocol: Analysed) -> None:
    with_protocol.reattribute(presences=water(3, 4, 5), rescan_unresolved_crops=True)

    assert with_protocol.new_calls == []


@pytest.mark.parametrize(
    ("error", "usage_calls"),
    [
        (RuntimeError(f"rejected key {GEMINI_KEY}"), 0),
        (GeminiCallBlockedError("pass2", BreakerReason.QUOTA_EXHAUSTED, "daily limit"), 0),
        (CapResolutionError("no JSON", token_usage=GeminiTokenUsage(call_count=1)), 1),
        (KeyError(), 0),
    ],
)
def test_a_failed_rescan_keeps_the_stored_readings(
    open_play: Analysed, error: Exception, usage_calls: int
) -> None:
    open_play.studio.resolver.error = error

    draft = open_play.reattribute(
        presences=[*water(*SIX_WITHOUT_SEVEN), *water(1, 2, 3, side_digit=2)],
        rescan_unresolved_crops=True,
    )

    (warning,) = draft.diagnostics.attribution_warnings
    assert warning.startswith("Crop sheets that could not be read again: 2 (")
    assert GEMINI_KEY not in warning
    total = open_play.draft.diagnostics.gemini_usage.total.call_count
    assert draft.diagnostics.gemini_usage.total.call_count == total + 2 * usage_calls
    restored = only(open_play.reattribute(presences=[]), wp.STEAL)
    assert restored.match_lineup_id == lineup_id(1, 7)


@pytest.mark.parametrize("damage", ["missing", "empty", "text"])
def test_a_damaged_sheet_is_reported(open_play: Analysed, damage: str) -> None:
    event = only(open_play.draft, wp.STEAL)
    sheet = open_play.studio.analyses.crop_sheet(open_play.project_id, event.id)
    if damage == "missing":
        sheet.unlink()
    else:
        sheet.write_bytes(b"" if damage == "empty" else b"not an image")

    draft = open_play.reattribute(presences=water(*SIX_WITHOUT_SEVEN), rescan_unresolved_crops=True)

    assert open_play.new_calls == []
    assert "could not be read again: 1" in draft.diagnostics.attribution_warnings[0]


def test_after_a_color_retry_the_second_sheet_is_read(open_play: Analysed) -> None:
    studio, event = open_play.studio, only(open_play.draft, wp.STEAL)
    draft, evidence = studio.analyses.draft_with_evidence(open_play.project_id)
    first = studio.analyses.crop_sheet(open_play.project_id, event.id)
    guest_event = only(open_play.draft, wp.STEAL, "guest")
    second = studio.analyses.crop_sheet(open_play.project_id, guest_event.id).read_bytes()
    first.with_name(f"{event.id}_retry.jpg").write_bytes(second)
    next(e for e in draft.events if e.id == event.id).has_retry_crop_sheet = True
    next(e for e in evidence.events if e.event_id == event.id).is_color_retry = True
    studio.analyses.save_revision(draft, evidence, studio.store.get(open_play.project_id))
    studio.resolver.caps["white"] = 4

    updated = open_play.reattribute(
        presences=water(*SIX_WITHOUT_SEVEN), rescan_unresolved_crops=True
    )

    (call,) = open_play.new_calls
    assert call["sheet"] == second
    steal = only(updated, wp.STEAL)
    # The player on the second sheet only ranks the candidates, see #208.
    assert steal.match_lineup_id is None
    assert steal.candidate_lineup_ids[0].cap_number == 4


def test_the_crops_of_a_sheet_can_be_read_by_a_local_ocr(open_play: Analysed) -> None:
    event = only(open_play.studio.analyze(open_play.project_id), wp.STEAL)
    path = open_play.studio.analyses.crop_sheet(open_play.project_id, event.id)

    sheet = read_contact_sheet(path.read_bytes())

    assert sheet is not None
    original = open_play.new_calls[0]["crops"]
    assert len(sheet.crops) == len(original) > 0
    for crop in sheet.crops:
        assert crop.crop_bgr.shape == (256, 256, 3)
        # The number of the crop must not be mistaken for a cap number.
        assert (crop.crop_bgr[:31, :63] == 24).all()


def test_the_resolver_of_a_rescan_follows_the_settings(open_play: Analysed) -> None:
    studio = open_play.studio

    rescan = CropSheetRescan(studio.settings, studio.analyses)
    resolver = build_cap_resolver(studio.settings)

    assert rescan._create_resolver is build_cap_resolver  # noqa: SLF001
    assert type(resolver).__name__ == "GeminiCropGridCapResolver"


# --------------------------------------------------------------------- what is refused


def test_a_project_needs_a_draft(tmp_path: Path) -> None:
    studio = FakeStudio(tmp_path / "projects")
    project_id = studio.add_project()
    request = StudioReattributeRequest(presences=water(2, 3))

    with pytest.raises(StudioDraftNotFoundError):
        studio.manager.reattribute(project_id, request)

    assert studio.store.get(project_id).presences == []
    studio.manager.shutdown()


def test_an_unknown_goalkeeper_changes_nothing(open_play: Analysed) -> None:
    wrong_team = StudioPeriodGoalkeepers(home_goalkeeper_lineup_id=lineup_id(2, 1))

    with pytest.raises(ValidationError, match="is not in the home lineup"):
        open_play.reattribute(goalkeepers_by_period={"1": wrong_team})

    assert open_play.studio.analyses.draft(open_play.project_id) == open_play.draft
    assert open_play.studio.store.get(open_play.project_id).goalkeepers_by_period == {}


def _definitions_without(*removed: UUID) -> list[dict[str, Any]]:
    return [
        definition
        for definition in studio_payload()["eventDefinitions"]
        if UUID(definition["id"]) not in removed
    ]


def _with_swapped_teams() -> dict[str, Any]:
    """The same match after somebody has noticed that home and guest were mixed up."""
    match = studio_payload()
    teams = {"home": match["teams"]["guest"], "guest": match["teams"]["home"]}
    return match | {
        "teams": teams,
        "homeLineup": match["guestLineup"],
        "guestLineup": match["homeLineup"],
    }


OTHER_SETUPS = [
    {"mode": "single_team", "single_team_side": "home"},
    {"studio_snapshot": studio_payload(eventDefinitions=_definitions_without(wp.STEAL))},
    {"studio_snapshot": _with_swapped_teams()},
]


@pytest.mark.parametrize("patch", OTHER_SETUPS)
def test_a_draft_of_another_match_setup_is_refused(
    open_play: Analysed, patch: dict[str, Any]
) -> None:
    open_play.studio.store.patch(open_play.project_id, StudioProjectPatchRequest(**patch))
    presences = water(2, 3)

    with pytest.raises(StudioDraftOutdatedError, match="analyze the project again"):
        open_play.reattribute(presences=presences)

    project = open_play.studio.store.get(open_play.project_id)
    assert project.presences == []
    assert project.analysis_state.is_stale


def test_a_stale_draft_can_still_be_updated(open_play: Analysed) -> None:
    open_play.studio.store.patch(
        open_play.project_id, StudioProjectPatchRequest(protocol=protocol_of(ROWS))
    )

    draft = open_play.reattribute(presences=water(*SIX_WITHOUT_SEVEN))

    assert only(draft, wp.STEAL).match_lineup_id is None
    assert open_play.studio.store.get(open_play.project_id).analysis_state.is_stale


def test_a_draft_without_its_evidence_is_refused(open_play: Analysed) -> None:
    draft = open_play.draft
    sheet = open_play.studio.analyses.crop_sheet(open_play.project_id, draft.events[0].id)
    sheet.with_name(evidence_name(draft.draft_id, draft.revision)).unlink()

    with pytest.raises(StudioProjectStorageError, match="analyze the project again"):
        open_play.reattribute()


def test_a_draft_changed_by_another_process_is_not_overwritten(
    open_play: Analysed, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio = open_play.studio
    other_process = studio.build_manager(studio.analyses)
    read = studio.analyses.draft_with_evidence
    resolve = studio.resolver.resolve

    def interrupted(*args: Any, **options: Any) -> Any:
        other_process.reattribute(open_play.project_id, StudioReattributeRequest())
        return resolve(*args, **options)

    monkeypatch.setattr(studio.resolver, "resolve", interrupted)
    presences = water(*SIX_WITHOUT_SEVEN)

    with pytest.raises(StudioProjectBusyError, match="changed in the meantime"):
        open_play.reattribute(presences=presences, rescan_unresolved_crops=True)

    assert read(open_play.project_id)[0].revision == open_play.draft.revision + 1
    other_process.shutdown()


def test_players_changed_during_a_rescan_are_not_overlooked(
    open_play: Analysed, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio, project_id = open_play.studio, open_play.project_id
    before = studio.analyses.draft_with_evidence(project_id)
    newest = water(2, 3, 4, 5, 6, 7, 13)
    presences = water(*SIX_WITHOUT_SEVEN)
    resolve = studio.resolver.resolve

    def change_players(*args: Any, **options: Any) -> Any:
        studio.store.patch(project_id, StudioProjectPatchRequest(presences=newest))
        return resolve(*args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(studio.resolver, "resolve", change_players)
        with pytest.raises(StudioProjectBusyError, match="players .* changed in the meantime"):
            open_play.reattribute(presences=presences, rescan_unresolved_crops=True)

    assert studio.analyses.draft_with_evidence(project_id) == before
    assert studio.store.get(project_id).presences == newest
    assert only(open_play.reattribute(), wp.STEAL).match_lineup_id == lineup_id(1, 7)


@pytest.mark.parametrize("setup", OTHER_SETUPS)
def test_a_match_setup_changed_during_a_rescan_is_not_overlooked(
    open_play: Analysed, monkeypatch: pytest.MonkeyPatch, setup: dict[str, Any]
) -> None:
    studio, project_id = open_play.studio, open_play.project_id
    before = studio.analyses.draft_with_evidence(project_id)
    presences = water(*SIX_WITHOUT_SEVEN)
    resolve = studio.resolver.resolve

    def change_setup(*args: Any, **options: Any) -> Any:
        studio.store.patch(project_id, StudioProjectPatchRequest(**setup))
        return resolve(*args, **options)

    monkeypatch.setattr(studio.resolver, "resolve", change_setup)

    with pytest.raises(StudioDraftOutdatedError, match="analyze the project again"):
        open_play.reattribute(presences=presences, rescan_unresolved_crops=True)

    assert studio.analyses.draft_with_evidence(project_id) == before


def test_the_teams_do_not_change_between_the_check_and_the_new_players(
    open_play: Analysed, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio, project_id = open_play.studio, open_play.project_id
    before = studio.analyses.draft_with_evidence(project_id)
    swap = StudioProjectPatchRequest(studio_snapshot=_with_swapped_teams())
    change = OtherThread(lambda: studio.store.patch(project_id, swap))
    project_patch, attribute = StudioReattributeRequest.project_patch, StudioAttributor.attribute

    def change_meanwhile(request: StudioReattributeRequest) -> StudioProjectPatchRequest | None:
        change.start()
        assert change.is_waiting()
        return project_patch(request)

    def attribute_afterwards(attributor: StudioAttributor, *args: Any) -> object:
        change.finish()
        return attribute(attributor, *args)

    monkeypatch.setattr(StudioReattributeRequest, "project_patch", change_meanwhile)
    monkeypatch.setattr(StudioAttributor, "attribute", attribute_afterwards)
    presences = water(*SIX_WITHOUT_SEVEN)

    with pytest.raises(StudioDraftOutdatedError, match="analyze the project again"):
        open_play.reattribute(presences=presences)

    assert change.error is None
    assert studio.analyses.draft_with_evidence(project_id) == before


# --------------------------------------------------------------------- one team only


def test_a_single_team_draft_is_updated_without_the_other_team(tmp_path: Path) -> None:
    vision = open_play_vision(
        seen(100.0, "STEAL"), seen(130.0, "STEAL", "blue", actor_bbox_normalized=OTHER_BOX)
    )
    studio = FakeStudio(tmp_path / "projects", vision, FakeCapResolver(white=7))
    project_id = studio.add_project(studio_snapshot=studio_payload(guestLineup=[]))
    studio.analyze(project_id)

    draft = studio.manager.reattribute(
        project_id, StudioReattributeRequest(presences=water(*SIX_WITHOUT_SEVEN))
    )

    (steal,) = draft.events
    assert (steal.team_side, steal.match_lineup_id) == ("home", None)
    studio.manager.shutdown()


def test_the_project_is_not_changed_by_an_empty_request(open_play: Analysed) -> None:
    before = open_play.studio.store.get(open_play.project_id)

    open_play.reattribute()

    after: StudioProject = open_play.studio.store.get(open_play.project_id)
    assert after == before
