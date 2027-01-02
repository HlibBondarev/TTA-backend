"""Roster fouls without a protocol row that the user calls errors of the secretary (#291)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from tests.protocol_support import lineup_id
from tests.studio_analysis_support import (
    FakeCapResolver,
    film,
    period_map,
    protocol_of,
    recordings_of,
    seen,
    studio_project,
    vision_of,
)
from tests.studio_workspace import FakeStudio, VisionGate
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalyzeRequest,
    StudioDraftEvent,
    StudioReattributeRequest,
)
from video_analyzer.studio.project_models import (
    DismissedRosterHint,
    StudioProject,
    StudioProjectPatchRequest,
)
from video_analyzer.studio.protocol_models import ProtocolUnplacedRosterHint

ROWS = [(1, "7:00", "white", 2, "\u0413"), (1, "2:00", "blue", 3, "\u0413")]
FOUL_SEC = 300.0
HINTED_CAP = 7


def _hint(cap_number: int, color: str = "blue") -> ProtocolUnplacedRosterHint:
    return ProtocolUnplacedRosterHint(
        team_side="guest" if color == "blue" else "home",
        cap_color=color,
        cap_number=cap_number,
        match_lineup_id=lineup_id(2 if color == "blue" else 1, cap_number),
        kind="exclusion",
        count=1,
        reason="roster mark without a row",
    )


HINTS = (_hint(HINTED_CAP), _hint(4, "white"))


def _dismissed(cap_number: int = HINTED_CAP, color: str = "blue") -> DismissedRosterHint:
    return DismissedRosterHint(cap_color=color, cap_number=cap_number)


def _patch(*hints: DismissedRosterHint) -> StudioProjectPatchRequest:
    return StudioProjectPatchRequest(dismissed_roster_hints=list(hints))


@pytest.fixture
def studio(tmp_path: Path) -> Iterator[FakeStudio]:
    """A match in which the video shows an exclusion that only a roster mark explains."""
    filmed = film(ROWS, lead_sec=6.0)
    vision = vision_of(filmed, seen(FOUL_SEC, "EXCLUSION", "blue"))
    studio = FakeStudio(tmp_path / "projects", vision, FakeCapResolver(white=None, blue=None))
    yield studio
    studio.manager.shutdown()


@pytest.fixture
def project_id(studio: FakeStudio) -> UUID:
    return studio.add_project(
        period_map(*recordings_of(film(ROWS, lead_sec=6.0)), folder="X:/missing"),
        protocol=protocol_of(ROWS, hints=HINTS),
    )


def _foul(draft: StudioAnalysisDraft) -> StudioDraftEvent | None:
    fouls = [e for e in draft.events if e.event_definition_id == wp.EXCLUSION]
    return fouls[0] if fouls else None


def _caps(draft: StudioAnalysisDraft) -> list[int]:
    return [hint.cap_number for hint in draft.unplaced_roster_hints]


# --------------------------------------------------------------------- the project


def test_dismissals_are_unique_and_sorted() -> None:
    project = studio_project(
        dismissed_roster_hints=[
            {"capColor": "white", "capNumber": 9},
            {"capColor": "blue", "capNumber": 7, "reason": "typo"},
            {"capColor": "white", "capNumber": 2},
            {"capColor": "blue", "capNumber": 7, "reason": "confirmed by the secretary"},
        ]
    )

    players = [hint.player for hint in project.dismissed_roster_hints]
    assert players == [("blue", 7), ("white", 2), ("white", 9)]
    assert project.dismissed_roster_hints[0].reason == "confirmed by the secretary"
    stored = StudioProject.model_validate_json(project.model_dump_json(by_alias=True))
    assert stored.dismissed_roster_hints == project.dismissed_roster_hints


@pytest.mark.parametrize("wrong", [{"capColor": "red", "capNumber": 7}, {"capColor": "blue"}])
def test_a_dismissal_names_a_player(wrong: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        StudioProjectPatchRequest.model_validate({"dismissedRosterHints": [wrong]})


def test_a_project_without_a_protocol_has_no_open_hints() -> None:
    assert studio_project().open_roster_hints == []
    assert studio_project(protocol=protocol_of(ROWS, hints=HINTS)).open_roster_hints == list(HINTS)


# --------------------------------------------------------------------- the analysis


def test_a_hint_keeps_the_foul_that_it_explains(studio: FakeStudio, project_id: UUID) -> None:
    draft = studio.analyze(project_id)

    foul = _foul(draft)
    assert foul is not None
    assert "MATCHES_UNPLACED_ROSTER_HINT" in foul.review_reasons
    assert foul.candidate_lineup_ids[0].match_lineup_id == lineup_id(2, HINTED_CAP)
    assert _caps(draft) == [HINTED_CAP, 4]


def test_a_dismissed_hint_explains_nothing(studio: FakeStudio, project_id: UUID) -> None:
    studio.store.patch(project_id, _patch(_dismissed(), _dismissed(12, "white")))

    draft = studio.analyze(project_id)

    assert _foul(draft) is None
    assert draft.diagnostics.protocol_dropped_visual_events == 1
    assert _caps(draft) == [4]


def test_a_dismissal_during_the_analysis_counts(studio: FakeStudio, project_id: UUID) -> None:
    gate = VisionGate(studio)
    studio.manager.start(project_id, StudioAnalyzeRequest())
    gate.wait_until_reached()
    studio.store.patch(project_id, _patch(_dismissed()))
    gate.opened.set()

    state = studio.wait(project_id).analysis_state

    assert (state.status, state.is_stale) == ("completed", False)
    assert _caps(studio.analyses.draft(project_id)) == [4]


# --------------------------------------------------------------------- the re-attribution


def test_a_dismissal_updates_the_draft_without_making_it_stale(
    studio: FakeStudio, project_id: UUID
) -> None:
    studio.analyze(project_id)

    patched = studio.store.patch(project_id, _patch(_dismissed()))
    assert not patched.analysis_state.is_stale
    draft = studio.manager.reattribute(project_id, StudioReattributeRequest())

    assert _caps(draft) == [4]
    foul = _foul(draft)
    assert foul is not None, "only the reviewer deletes events"
    assert foul.needs_review
    reasons = {candidate.reason for candidate in foul.candidate_lineup_ids}
    assert "Roster foul without a protocol row" not in reasons


def test_a_dismissal_can_be_taken_back(studio: FakeStudio, project_id: UUID) -> None:
    before = studio.analyze(project_id)
    studio.store.patch(project_id, _patch(_dismissed()))
    studio.manager.reattribute(project_id, StudioReattributeRequest())

    studio.store.patch(project_id, _patch())
    draft = studio.manager.reattribute(project_id, StudioReattributeRequest())

    assert draft.unplaced_roster_hints == before.unplaced_roster_hints
    restored, original = _foul(draft), _foul(before)
    assert restored is not None
    assert original is not None
    assert restored.candidate_lineup_ids == original.candidate_lineup_ids
