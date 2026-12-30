"""Hints at substitutions that only the caps in the video reveal (#285)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from tests.cap_ocr_support import gemini_reply
from tests.protocol_support import lineup_id, studio_payload
from tests.studio_analysis_support import presence
from tests.studio_workspace import FakeStudio
from tests.test_studio_attribution import (
    STARTING_SEVEN,
    attribute,
    entry,
    guest,
    home,
    in_water,
)
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.studio.draft_entry import DraftEntry
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioReattributeRequest,
    VisualSubstitutionHint,
    VisualSubstitutionHintReason,
)

PRESENCES = in_water(*STARTING_SEVEN)
WITHOUT_SEVEN = [presence(lineup_id(1, number), 0.0, 600.0) for number in range(1, 7)]


def _hints(*entries: DraftEntry, **project: Any) -> list[VisualSubstitutionHint]:
    return attribute(entries, **({"presences": PRESENCES} | project)).substitution_hints


def _reading(cap: int, confidence: float = 0.95, color: str | None = "white") -> dict[str, Any]:
    return {"cap": cap, "raw_response": gemini_reply(cap, confidence, color)}


# --------------------------------------------------------------------- when there is a hint


def test_a_clear_cap_of_the_bench_is_a_hint_and_nothing_more() -> None:
    turnover = entry(wp.TURNOVER, 100.0, cap=9)

    (hint,) = _hints(turnover)

    assert hint.event_id == turnover.event.id
    assert (hint.team_side, hint.match_lineup_id, hint.cap_number) == ("home", home(9), 9)
    assert (hint.period_number, hint.video_time_sec) == (1, 100.0)
    assert (hint.event_name, hint.cap_confidence) == (turnover.event.event_name, 0.95)
    assert hint.reason == VisualSubstitutionHintReason.VISUAL_CAP_ON_BENCH
    assert "cap 9 (home)" in hint.message
    assert "100.0s" in hint.message
    # The event itself is judged as before.
    assert turnover.event.match_lineup_id is None
    assert turnover.event.needs_review
    assert home(9) not in {item.match_lineup_id for item in turnover.event.candidate_lineup_ids}


def test_hints_are_in_the_order_of_the_video() -> None:
    goal = entry(wp.GOAL, 101.0, cap=9)
    # An assist is attributed after the goal that it led to.
    assist = entry(wp.ASSIST, 100.0, cap=10, leads_to=goal)
    steal = entry(wp.STEAL, 50.0, "guest", raw_response=gemini_reply(9, 0.95, "blue"))

    hints = _hints(
        goal, assist, steal, presences=[*PRESENCES, *in_water(*STARTING_SEVEN, side_digit=2)]
    )

    assert [hint.match_lineup_id for hint in hints] == [guest(9), home(10), home(9)]


def test_the_lowest_confidence_still_counts() -> None:
    assert len(_hints(entry(wp.TURNOVER, 100.0, **_reading(9, 0.85)))) == 1


def test_a_cap_without_a_reported_color_counts() -> None:
    assert len(_hints(entry(wp.TURNOVER, 100.0, **_reading(9, color=None)))) == 1


# --------------------------------------------------------------------- when there is none


@pytest.mark.parametrize(
    "item",
    [
        pytest.param(lambda: entry(wp.TURNOVER, 100.0, cap=5), id="in the water"),
        pytest.param(lambda: entry(wp.TURNOVER, 100.0), id="no reading"),
        pytest.param(lambda: entry(wp.TURNOVER, 100.0, **_reading(9, 0.84)), id="uncertain"),
        pytest.param(lambda: entry(wp.TURNOVER, 100.0, **_reading(9, color="blue")), id="color"),
        pytest.param(lambda: entry(wp.TURNOVER, 100.0, **_reading(99)), id="unknown cap"),
        pytest.param(lambda: entry(wp.TURNOVER, None, cap=9), id="not in the video"),
        pytest.param(lambda: entry(wp.TIMEOUT, 100.0, cap=9), id="team event"),
        pytest.param(lambda: entry(wp.SAVE, 100.0, **_reading(13, color="red")), id="goalkeeper"),
        pytest.param(lambda: entry(wp.TURNOVER, 100.0, cap=9, player=home(9)), id="protocol"),
        pytest.param(lambda: entry(wp.TURNOVER, 100.0, cap=9, source="protocol"), id="open row"),
    ],
)
def test_nothing_else_is_a_hint(item: Any) -> None:
    assert _hints(item()) == []


def test_a_cap_that_two_players_wear_is_no_hint() -> None:
    lineup = studio_payload()["homeLineup"]
    for player in lineup:
        # Player 7 is in the water, and player 9 is on the bench.
        player["number"] = 9 if player["number"] == 7 else player["number"]

    hints = [
        _hints(
            entry(wp.TURNOVER, 100.0, cap=9),
            studio_snapshot=studio_payload(homeLineup=players),
        )
        for players in (lineup, lineup[::-1])
    ]

    assert hints == [[], []]


def test_without_presences_nobody_is_on_the_bench() -> None:
    assert _hints(entry(wp.TURNOVER, 100.0, cap=9), presences=[]) == []


def test_an_excluded_player_is_not_on_the_bench() -> None:
    exclusion = entry(wp.EXCLUSION, 100.0, player=home(5))

    assert _hints(exclusion, entry(wp.TURNOVER, 105.0, cap=5)) == []


def test_a_disqualified_player_is_no_candidate_for_a_hint() -> None:
    red_card = entry(wp.RED_CARD, 100.0, player=home(9))

    assert _hints(red_card, entry(wp.TURNOVER, 300.0, cap=9)) == []


# --------------------------------------------------------------------- analysis and re-attribution


def _benched(draft: StudioAnalysisDraft) -> list[tuple[UUID, float]]:
    return [(hint.match_lineup_id, hint.video_time_sec) for hint in draft.visual_substitution_hints]


def test_the_analysis_already_has_the_hints(tmp_path: Path) -> None:
    studio = FakeStudio(tmp_path / "projects")
    try:
        project_id = studio.add_project(presences=WITHOUT_SEVEN)
        draft = studio.analyze(project_id)
        stored = studio.analyses.draft(project_id)
    finally:
        studio.manager.shutdown()

    assert _benched(draft) == [(lineup_id(1, 7), 100.0)]
    assert stored.visual_substitution_hints == draft.visual_substitution_hints


def test_every_reattribution_brings_the_hints_up_to_date(
    analysed_studio: tuple[FakeStudio, UUID],
) -> None:
    studio, project_id = analysed_studio
    before = studio.analyses.draft(project_id)

    benched = studio.manager.reattribute(
        project_id, StudioReattributeRequest(presences=WITHOUT_SEVEN)
    )
    entered = studio.manager.reattribute(
        project_id,
        StudioReattributeRequest(
            presences=[*WITHOUT_SEVEN, presence(lineup_id(1, 7), 90.0, 600.0)]
        ),
    )

    assert before.visual_substitution_hints == []
    assert _benched(benched) == [(lineup_id(1, 7), 100.0)]
    assert entered.visual_substitution_hints == []
    assert studio.analyses.draft(project_id).visual_substitution_hints == []


def test_a_draft_from_before_the_hints_can_still_be_read(
    analysed_studio: tuple[FakeStudio, UUID],
) -> None:
    studio, project_id = analysed_studio
    document = studio.analyses.draft(project_id).model_dump(mode="json", by_alias=True)
    del document["visualSubstitutionHints"]
    for name in ("pass1CachedChunks", "protocolRefinedCount"):
        del document["diagnostics"][name]

    draft = StudioAnalysisDraft.model_validate(document)

    assert draft.schema_version == "1.0"
    assert draft.visual_substitution_hints == []
