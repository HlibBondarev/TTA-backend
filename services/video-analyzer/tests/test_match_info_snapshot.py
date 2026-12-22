"""Tests for the optional review video location of the match snapshot."""

from __future__ import annotations

from typing import Any

import pytest

from video_analyzer.schemas import MatchInfoSnapshot


def _match_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "0f8fad5b-d9cb-469f-a165-70867728950e",
        "tournamentId": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
        "tournamentName": "Super League",
        "scheduledAt": "2026-12-05T10:00:00Z",
    }
    return payload | overrides


def test_review_video_url_defaults_to_none_when_snapshot_omits_it() -> None:
    assert MatchInfoSnapshot.model_validate(_match_payload()).review_video_url is None


@pytest.mark.parametrize("url", [None, "https://video.example/match.mp4"])
def test_review_video_url_is_parsed_from_camel_case(url: str | None) -> None:
    snapshot = MatchInfoSnapshot.model_validate(_match_payload(reviewVideoUrl=url))

    assert snapshot.review_video_url == url
