"""Optional ``runtimeHints.finalScore`` review gate (#236)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from tests.support import SAMPLE_SNAPSHOT_PATH, make_candidate, make_context
from tests.test_orchestrator_and_api import MockPass1Analyzer, _orchestrator_with
from video_analyzer import cli
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.schemas.request import AnalyzeJobRequest, FinalScoreHint, RuntimeHints
from video_analyzer.sport import DefaultProfile
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.goal_stoppage import check_final_score
from video_analyzer.verifier.models import FINAL_SCORE_MISMATCH_REASON

PROFILE = WaterPoloProfile()


def _goals(tracked: int, opponent: int) -> list[Pass1EventCandidate]:
    context = make_context()
    return [
        make_candidate(context, "Goal", is_positive=index < tracked, time_sec=50.0 * (index + 1))
        for index in range(tracked + opponent)
    ]


def _score(tracked: int, opponent: int) -> FinalScoreHint:
    return FinalScoreHint(tracked=tracked, opponent=opponent)


def _flagged(events: Sequence[Pass1EventCandidate]) -> list[bool]:
    """Polarity of every goal flagged for the score mismatch."""
    return [
        event.definition.is_positive
        for event in events
        if event.needs_review and FINAL_SCORE_MISMATCH_REASON in event.review_reasons
    ]


# ------------------------------------------------------------------ hint


def test_final_score_hint_round_trips_in_camel_case() -> None:
    hints = RuntimeHints.model_validate({"finalScore": {"tracked": 5, "opponent": 7}})

    assert hints.final_score == _score(5, 7)
    dumped = hints.model_dump(mode="json", by_alias=True)
    assert dumped["finalScore"] == {"tracked": 5, "opponent": 7}


def test_final_score_hint_is_optional() -> None:
    assert RuntimeHints().final_score is None


@pytest.mark.parametrize(
    "payload",
    [
        {"tracked": -1, "opponent": 7},
        {"tracked": 5, "opponent": -1},
        {"tracked": 5},
        {"opponent": 7},
        {"tracked": 5.5, "opponent": 7},
        {"tracked": "five", "opponent": 7},
        "5-7",
    ],
)
def test_final_score_hint_rejects_invalid_scores(payload: Any) -> None:
    with pytest.raises(ValidationError):
        RuntimeHints.model_validate({"finalScore": payload})


# ------------------------------------------------------------------ check


@pytest.mark.parametrize(("tracked", "opponent"), [(0, 0), (2, 3)])
def test_matching_score_changes_nothing(tracked: int, opponent: int) -> None:
    goals = _goals(tracked, opponent)

    assert check_final_score(goals, _score(tracked, opponent), PROFILE) == []
    assert all(not goal.needs_review and goal.review_reasons == [] for goal in goals)


@pytest.mark.parametrize(
    ("expected", "flagged"),
    [
        ((1, 3), [True, True]),
        ((2, 2), [False, False, False]),
        ((1, 2), [True, True, False, False, False]),
        ((3, 2), [False, False, False]),
        ((3, 4), []),
    ],
    ids=["tracked-excess", "opponent-excess", "both-excess", "one-of-each", "only-missing"],
)
def test_only_goals_of_a_team_with_too_many_goals_are_flagged(
    expected: tuple[int, int], flagged: list[bool]
) -> None:
    goals = _goals(2, 3)

    warnings = check_final_score(goals, _score(*expected), PROFILE)

    assert _flagged(goals) == flagged
    assert len(goals) == 5
    assert len(warnings) == 1
    assert warnings[0].startswith(f"{FINAL_SCORE_MISMATCH_REASON}: detected 2-3")
    assert f"expected {expected[0]}-{expected[1]}" in warnings[0]


def test_other_events_are_neither_counted_nor_flagged() -> None:
    steal = make_candidate(make_context(), "Steal", time_sec=10.0)

    check_final_score([steal, *_goals(1, 0)], _score(0, 0), PROFILE)

    assert steal.needs_review is False
    assert steal.review_reasons == []


def test_the_reason_is_added_once() -> None:
    goals = _goals(1, 0)

    check_final_score(goals, _score(0, 0), PROFILE)
    check_final_score(goals, _score(0, 0), PROFILE)

    assert goals[0].review_reasons == [FINAL_SCORE_MISMATCH_REASON]


def test_a_corrected_score_removes_only_the_stale_reason() -> None:
    goals = _goals(1, 1)
    check_final_score(goals, _score(0, 0), PROFILE)
    goals[1].review_reasons.append("UNVERIFIED")

    warnings = check_final_score(goals, _score(0, 1), PROFILE)

    assert len(warnings) == 1
    assert [goal.review_reasons for goal in goals] == [
        [FINAL_SCORE_MISMATCH_REASON],
        ["UNVERIFIED"],
    ]
    assert check_final_score(goals, _score(1, 1), PROFILE) == []
    assert [goal.review_reasons for goal in goals] == [[], ["UNVERIFIED"]]
    # Something else may have asked for the review, so the flag itself is never cleared.
    assert all(goal.needs_review for goal in goals)


def test_a_profile_without_goal_definitions_cannot_be_compared() -> None:
    goals = _goals(1, 0)

    assert check_final_score(goals, _score(0, 0), DefaultProfile()) == []
    assert goals[0].review_reasons == []


# ------------------------------------------------------------------ pipeline


@pytest.mark.parametrize(
    ("final_score", "mismatch"), [(None, False), ((0, 1), False), ((1, 0), True)], ids=str
)
def test_pipeline_compares_the_final_score_only_when_given(
    sample_job_request: AnalyzeJobRequest,
    tmp_path: Path,
    final_score: tuple[int, int] | None,
    mismatch: bool,
) -> None:
    hint = None if final_score is None else _score(*final_score)
    request = sample_job_request.model_copy(
        update={
            "runtime_hints": sample_job_request.runtime_hints.model_copy(
                update={"final_score": hint}
            )
        }
    )

    # A steal and one conceded goal: the score is 0-1.
    draft = _orchestrator_with(tmp_path, pass1=MockPass1Analyzer()).run(request)

    steal, goal = draft.events
    assert (FINAL_SCORE_MISMATCH_REASON in goal.review_reasons) is mismatch
    assert FINAL_SCORE_MISMATCH_REASON not in steal.review_reasons
    warned = [w for w in draft.diagnostics.warnings if w.startswith(FINAL_SCORE_MISMATCH_REASON)]
    assert len(warned) == int(mismatch)


# ------------------------------------------------------------------ CLI


def _analyze_args(video: Path, out: Path, *extra: str) -> list[str]:
    return [
        "analyze",
        "--video",
        str(video),
        "--snapshot",
        str(SAMPLE_SNAPSHOT_PATH),
        "--out",
        str(out),
        *extra,
    ]


@pytest.mark.parametrize("command", ["analyze", "replay-goal-stoppages"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [("5-7", (5, 7)), ("5:7", (5, 7)), ("0-0", (0, 0)), ("12:10", (12, 10)), (" 5 - 7 ", (5, 7))],
)
def test_cli_parses_the_final_score(
    tmp_path: Path, command: str, text: str, expected: tuple[int, int]
) -> None:
    argv = {
        "analyze": _analyze_args(tmp_path / "match.mp4", tmp_path / "draft.json"),
        "replay-goal-stoppages": ["replay-goal-stoppages", "--draft", "draft.json"],
    }[command]

    args = cli.build_parser().parse_args([*argv, "--final-score", text])

    assert args.final_score == _score(*expected)


@pytest.mark.parametrize(
    "text", ["", "5", "5-", "-7", "5-7-9", "a-b", "5.5-7", "5/7", "-1-7", "\u0665-\u0667"]
)
def test_cli_rejects_an_invalid_final_score(capsys: pytest.CaptureFixture[str], text: str) -> None:
    parser = cli.build_parser()
    argv = ["replay-goal-stoppages", "--draft", "draft.json", f"--final-score={text}"]

    with pytest.raises(SystemExit) as error:
        parser.parse_args(argv)

    assert error.value.code == 2
    assert "invalid final score" in capsys.readouterr().err


@pytest.mark.parametrize(("extra", "expected"), [([], None), (["--final-score", "5-7"], (5, 7))])
def test_cli_analyze_passes_the_final_score_to_the_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: list[str],
    expected: tuple[int, int] | None,
) -> None:
    video = tmp_path / "match.mp4"
    video.write_bytes(b"dummy")
    received: list[AnalyzeJobRequest] = []

    class _Recorder:
        def run(self, request: AnalyzeJobRequest, **kwargs: Any):
            received.append(request)
            return _orchestrator_with(tmp_path, pass1=MockPass1Analyzer()).run(request)

    monkeypatch.setattr(cli, "build_default_orchestrator", lambda settings: _Recorder())

    assert cli.main(_analyze_args(video, tmp_path / "draft.json", *extra)) == 0
    assert received[0].runtime_hints.final_score == (
        None if expected is None else _score(*expected)
    )
