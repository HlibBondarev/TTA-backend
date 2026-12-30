"""Builders for paper protocol tests: studio snapshots, sheets, images and a fake parser."""

from __future__ import annotations

import base64
import json
from collections import Counter
from collections.abc import Sequence
from io import BytesIO
from typing import Any
from uuid import UUID

from PIL import ExifTags, Image

from tests.support import SAMPLE_SNAPSHOT_PATH
from video_analyzer.schemas.draft import GeminiStageUsageDiagnostics, GeminiTokenUsage
from video_analyzer.schemas.request import MatchStudioSnapshot
from video_analyzer.studio.protocol_image import ProtocolImage
from video_analyzer.studio.protocol_models import RawProtocolExtraction
from video_analyzer.studio.protocol_parser import BaseProtocolParser, ProtocolExtraction
from video_analyzer.studio.protocol_validator import ValidatedProtocol, validate_protocol

Row = tuple[int, str, str | None, int | None, str]
"""``(period, clock, cap color, cap number, action code)``."""

# EXIF orientation value "rotate 90 degrees clockwise to view".
_ROTATE_CLOCKWISE_TO_VIEW = 6
PERIODS = 4
LINEUP_SIZE = 15
HOME_TEAM = "Динамо Львів"
GUEST_TEAM = "Харків Політехнік"
_SURNAMES = (
    "Шевченко Бондаренко Коваленко Ткаченко Кравчук Олійник Лисенко Марченко Савчук Руденко "
    "Петренко Мельник Гончар Поліщук Яременко"
).split()
_GUEST_SURNAMES = (
    "Захарчук Дмитрук Федоров Василенко Гнатюк Іваненко Юрченко Жук Цимбал Білик "
    "Нестеренко Романюк Щербина Остапчук Кириленко"
).split()
SURNAMES = {"white": _SURNAMES, "blue": _GUEST_SURNAMES}

_FOUL_MARK_BY_CODE = {"В": "X", "П": "П", "ВЗ": "ВЗ", "БЗ": "БЗ", "ЧК": "ЧК"}

CLEAN_ROWS: tuple[Row, ...] = (
    (1, "8:00", "white", 4, "В"),
    (1, "7:10", "white", 2, "Г"),
    (1, "5:42", "blue", 7, "В"),
    (1, "5:30", "white", 5, "Г"),
    (1, "3:15", "blue", 9, "Г"),
    (1, "0:00", "blue", 3, "В"),
    (2, "7:35", "blue", 9, "Г"),
    (2, "6:20", "white", 6, "П"),
    (2, "6:20", "blue", 8, "НР"),
    (2, "4:05", "white", None, "ТА"),
    (2, "2:12", "white", 2, "Г"),
    (2, "1:19", "blue", 10, "П"),
    (2, "1:19", "white", 5, "Г"),
    (3, "6:43", "white", 4, "В"),
    (3, "5:55", "blue", 11, "Г"),
    (3, "3:33", "blue", 7, "ВЗ"),
    (3, "3:33", "white", 6, "ВЗ"),
    (3, "1:01", "blue", None, "ТА"),
    (4, "7:59", "white", 2, "Г"),
    (4, "4:44", "blue", 12, "ЖК"),
    (4, "2:20", "blue", 9, "Г"),
    (4, "0:07", "white", 3, "Г"),
)
"""A complete, internally consistent 4-period match: white (home) wins 6-4."""


def _lineup(side_digit: int, surnames: Sequence[str]) -> list[dict[str, Any]]:
    raw = json.loads(SAMPLE_SNAPSHOT_PATH.read_text(encoding="utf-8"))["lineup"]
    return [
        entry
        | {
            "id": str(lineup_id(side_digit, entry["number"])),
            "firstName": "Іван",
            "lastName": surnames[entry["number"] - 1],
        }
        for entry in raw
    ]


def lineup_id(side_digit: int, number: int) -> UUID:
    """Lineup entry id of a test player (``1``: home, ``2``: guest)."""
    return UUID(f"{side_digit}0000000-0000-0000-0000-{number:012d}")


def studio_payload(**overrides: Any) -> dict[str, Any]:
    """The JSON of a dual-team ``studio-snapshot`` response."""
    raw = json.loads(SAMPLE_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    home, guest = raw["teams"]["home"], raw["teams"]["guest"]
    payload = {
        "match": raw["match"] | {"reviewVideoUrl": None},
        "teams": {"home": home | {"name": HOME_TEAM}, "guest": guest | {"name": GUEST_TEAM}},
        "sport": raw["sport"],
        "sportConfiguration": raw["sportConfiguration"],
        "homeLineup": _lineup(1, _SURNAMES),
        "guestLineup": _lineup(2, _GUEST_SURNAMES),
        "eventDefinitions": raw["eventDefinitions"],
        "eventDefinitionPairs": raw["eventDefinitionPairs"],
    }
    return payload | overrides


def studio_snapshot(**overrides: Any) -> MatchStudioSnapshot:
    """A parsed dual-team snapshot."""
    return MatchStudioSnapshot.model_validate(studio_payload(**overrides))


def sheet_payload(rows: Sequence[Row] = CLEAN_ROWS) -> dict[str, Any]:
    """Raw extraction JSON whose rosters, totals and running score all agree with ``rows``."""
    return {
        "header": {
            "game_number": "17",
            "white_team_name": HOME_TEAM,
            "blue_team_name": GUEST_TEAM,
            "venue": "Басейн",
            "date": "05.12.2026",
            "time": "12:00",
        },
        "rosters": {color: _roster(color, rows) for color in ("white", "blue")},
        "events": _events(rows),
        "score_summary": {color: _team_score(color, rows) for color in ("white", "blue")},
    }


def _events(rows: Sequence[Row]) -> list[dict[str, Any]]:
    score = {"white": 0, "blue": 0}
    events = []
    for period, clock, color, cap, code in rows:
        is_goal = code == "Г" and color is not None
        if is_goal:
            score[color] += 1
        events.append(
            {
                "period_number": period,
                "clock": clock,
                "cap_number": cap,
                "cap_color": color,
                "action_code": code,
                "running_score": f"{score['white']}-{score['blue']}" if is_goal else None,
            }
        )
    return events


def _goals(color: str, rows: Sequence[Row]) -> Counter[tuple[int | None, int]]:
    return Counter((row[3], row[0]) for row in rows if row[2] == color and row[4] == "Г")


def _period_goals(color: str, rows: Sequence[Row]) -> list[int]:
    goals = _goals(color, rows)
    return [
        sum(count for (_, period), count in goals.items() if period == number)
        for number in range(1, PERIODS + 1)
    ]


def _roster(color: str, rows: Sequence[Row]) -> dict[str, Any]:
    goals = _goals(color, rows)
    players = [
        {
            "cap_number": cap,
            "player_name": f"{SURNAMES[color][cap - 1]} І.",
            "participated": True,
            "foul_marks": [
                _FOUL_MARK_BY_CODE[row[4]]
                for row in rows
                if row[2] == color and row[3] == cap and row[4] in _FOUL_MARK_BY_CODE
            ],
            "goals_by_period": [goals[cap, period] for period in range(1, PERIODS + 1)],
        }
        for cap in range(1, LINEUP_SIZE + 1)
    ]
    return {"players": players, "total_goals_by_period": _period_goals(color, rows)}


def _team_score(color: str, rows: Sequence[Row]) -> dict[str, Any]:
    by_period = _period_goals(color, rows)
    return {
        "goals_by_period": by_period,
        "shootout_goals": None,
        "total_goals": sum(by_period),
        "timeout_periods": [row[0] for row in rows if row[2] == color and row[4] == "ТА"],
    }


def player(sheet: dict[str, Any], color: str, cap: int) -> dict[str, Any]:
    """The mutable roster row of one player."""
    return sheet["rosters"][color]["players"][cap - 1]


def validate_sheet(
    sheet: dict[str, Any], snapshot: MatchStudioSnapshot | None = None, hint: Any = None
) -> ValidatedProtocol:
    """Validate a raw extraction payload against a snapshot (dual-team by default)."""
    extraction = RawProtocolExtraction.model_validate(sheet)
    return validate_protocol(extraction, snapshot or studio_snapshot(), hint)


def image_bytes(image_format: str = "JPEG", size: tuple[int, int] = (64, 48)) -> bytes:
    """A small valid encoded image."""
    buffer = BytesIO()
    Image.effect_noise(size, 60).convert("RGB").save(buffer, format=image_format)
    return buffer.getvalue()


def two_color_image(
    size: tuple[int, int], image_format: str = "JPEG", *, is_rotated_photo: bool = False
) -> bytes:
    """An encoded image whose upright view has a red left and a blue right half.

    Args:
        size: Upright width and height.
        image_format: Pillow format name.
        is_rotated_photo: Store the pixels turned by 90 degrees plus the EXIF orientation that
            restores the upright view, like a phone camera.
    """
    width, height = size
    upright = Image.new("RGB", size, "red")
    upright.paste("blue", (width // 2, 0, width, height))
    exif = Image.Exif()
    if is_rotated_photo:
        upright = upright.transpose(Image.Transpose.ROTATE_90)
        exif[ExifTags.Base.Orientation] = _ROTATE_CLOCKWISE_TO_VIEW
    buffer = BytesIO()
    upright.save(buffer, format=image_format, exif=exif)
    return buffer.getvalue()


def image_base64(image_format: str = "JPEG") -> str:
    """A small valid image as raw base64."""
    return base64.b64encode(image_bytes(image_format)).decode("ascii")


class FakeProtocolParser(BaseProtocolParser):
    """Runs the real image checks and validation around a canned extraction or failure."""

    def __init__(self, sheet: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.images: list[ProtocolImage] = []
        self._sheet = sheet or sheet_payload()
        self._error = error

    def extract(self, image: ProtocolImage, snapshot: MatchStudioSnapshot) -> ProtocolExtraction:
        self.images.append(image)
        if self._error is not None:
            raise self._error
        return ProtocolExtraction(
            protocol=RawProtocolExtraction.model_validate(self._sheet),
            usage=GeminiStageUsageDiagnostics(
                model="fake-model", usage=GeminiTokenUsage(call_count=1, total_tokens=1234)
            ),
        )
