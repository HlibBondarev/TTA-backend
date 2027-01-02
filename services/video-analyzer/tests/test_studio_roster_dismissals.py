"""Roster fouls without a protocol row that the user calls errors of the secretary (#291)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from tests.protocol_support import lineup_id
from tests.studio_analysis_support import (
    OTHER_BOX,
    FakeCapResolver,
    film,
    period_map,
    presence,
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
from video_analyzer.studio.errors import StudioProjectBusyError
from video_analyzer.studio.project_models import (
    DismissedRosterHint,
    StudioProject,
    StudioProjectPatchRequest,
)
from video_analyzer.studio.protocol_models import ProtocolUnplacedRosterHint

ROWS = [(1, "7:00", "white", 2, "\u0413"), (1, "2:00", "blue", 3, "\u0413")]
FOUL_SEC = 300.0
HINTED_CAP = 7
HINT_REASON = "MATCHES_UNPLACED_ROSTER_HINT"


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
    # The fouled player is seen as well, so the other team gets an event of its own.
    foul = seen(FOUL_SEC, "EXCLUSION", "blue", secondary_actor_bbox_normalized=OTHER_BOX)
    vision = vision_of(filmed, foul)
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


def _foul_of(draft: StudioAnalysisDraft) -> StudioDraftEvent:
    foul = _foul(draft)
    assert foul is not None
    return foul


def _hinted_events(draft: StudioAnalysisDraft) -> set[UUID]:
    """Return the kinds of the events that a roster hint may explain."""
    return {e.event_definition_id for e in draft.events if HINT_REASON in e.review_reasons}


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
    assert HINT_REASON in foul.review_reasons
    assert _hinted_events(draft) == {wp.EXCLUSION, wp.EXCLUSION_EARNED}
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
    assert HINT_REASON not in foul.review_reasons
    assert _hinted_events(draft) == set(), "the other team's view of the foul has no reason either"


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
    assert HINT_REASON in restored.review_reasons
    assert restored.review_reasons == original.review_reasons
    assert _hinted_events(draft) == {wp.EXCLUSION, wp.EXCLUSION_EARNED}


def test_another_dismissal_does_not_touch_the_foul(studio: FakeStudio, project_id: UUID) -> None:
    studio.analyze(project_id)
    studio.store.patch(project_id, _patch(_dismissed(4, "white")))

    draft = studio.manager.reattribute(project_id, StudioReattributeRequest())

    assert _caps(draft) == [HINTED_CAP]
    assert _hinted_events(draft) == {wp.EXCLUSION, wp.EXCLUSION_EARNED}


def test_a_hint_about_a_cap_in_no_lineup_counts_until_it_is_dismissed(studio: FakeStudio) -> None:
    unknown = _hint(HINTED_CAP).model_copy(update={"match_lineup_id": None})
    project_id = studio.add_project(
        period_map(*recordings_of(film(ROWS, lead_sec=6.0)), folder="X:/missing"),
        protocol=protocol_of(ROWS, hints=(unknown, _hint(4, "white"))),
    )

    assert HINT_REASON in _foul_of(studio.analyze(project_id)).review_reasons

    studio.store.patch(project_id, _patch(_dismissed()))
    draft = studio.manager.reattribute(project_id, StudioReattributeRequest())
    assert HINT_REASON not in _foul_of(draft).review_reasons


# --------------------------------------------------------------------- during a rescan


def _patch_during_the_rescan(
    studio: FakeStudio,
    project_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
    patch: StudioProjectPatchRequest,
) -> None:
    """Let the next crop sheet show guest #5, and change the project while it is being read."""
    resolve = studio.resolver.resolve

    def change_meanwhile(*args: Any, **options: Any) -> Any:
        studio.store.patch(project_id, patch)
        return resolve(*args, **options)

    studio.resolver.caps = {"blue": 5}
    monkeypatch.setattr(studio.resolver, "resolve", change_meanwhile)


def test_a_dismissal_during_a_rescan_keeps_the_new_readings(
    studio: FakeStudio, project_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _foul_of(studio.analyze(project_id)).match_lineup_id is None
    first_calls = len(studio.resolver.calls)
    _patch_during_the_rescan(studio, project_id, monkeypatch, _patch(_dismissed()))

    request = StudioReattributeRequest(rescan_unresolved_crops=True)
    draft = studio.manager.reattribute(project_id, request)

    foul = _foul_of(draft)
    assert foul.candidate_lineup_ids[0].match_lineup_id == lineup_id(2, 5), "the new reading counts"
    assert foul.cap_confidence == pytest.approx(0.95)
    assert _caps(draft) == [4]
    assert _hinted_events(draft) == set()
    assert foul.needs_review, "the protocol does not record this foul"
    assert draft.diagnostics.rescanned_crop_count == 2
    assert len(studio.resolver.calls) == first_calls + 2, "one look at each player"
    assert studio.analyses.draft(project_id) == draft
    again = studio.manager.reattribute(project_id, request)
    assert len(studio.resolver.calls) == first_calls + 2, "the readings were saved"
    assert _foul_of(again).candidate_lineup_ids == foul.candidate_lineup_ids


def test_new_players_still_stop_a_rescan_with_a_dismissal(
    studio: FakeStudio, project_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = studio.analyze(project_id)
    players = [presence(lineup_id(2, 5), 0.0, 400.0)]
    patch = StudioProjectPatchRequest(dismissed_roster_hints=[_dismissed()], presences=players)
    _patch_during_the_rescan(studio, project_id, monkeypatch, patch)
    request = StudioReattributeRequest(rescan_unresolved_crops=True)

    with pytest.raises(StudioProjectBusyError, match="players .* changed in the meantime"):
        studio.manager.reattribute(project_id, request)

    assert studio.analyses.draft(project_id) == before
