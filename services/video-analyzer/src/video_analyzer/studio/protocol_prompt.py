"""Prompt and response schema for reading the FWP Ukraine ``ПРОТОКОЛ ГРИ`` score sheet."""

from __future__ import annotations

from typing import Any

from video_analyzer.studio.protocol_models import CAP_COLORS, ProtocolActionCode, ProtocolFoulMark

_PROMPT_TEMPLATE = """\
You are transcribing a photo or scan of a handwritten water polo score sheet of the Ukrainian \
Water Polo Federation (printed title: ПРОТОКОЛ ГРИ). The photo may be rotated or taken at an angle.
The match has {periods} regular periods of {minutes}:00 minutes. The game clock counts DOWN from \
{minutes}:00 to 0:00 in every period.

INPUT IMAGES
- Image 1 is the full score sheet. It is authoritative for the layout: which table, side, block, \
row and column a mark belongs to.
- When additional zoomed images are attached, they show parts of the SAME sheet in more detail:
  Image 2 zooms the LEFT (White) roster and the bottom-left result and timeout box.
  Image 3 zooms the RIGHT (Blue) roster and the bottom-right timeout box.
  Image 4 zooms the lower center of the chronological table.
- Use the zoomed images to read thin tally marks and cramped bottom rows. Their edges cut through \
neighbouring tables and rows: take the position of every row from Image 1.
- Never duplicate rows across images: a row, mark or player visible in several images is one and \
the same and is returned once.

GENERAL RULES
- Transcribe exactly what is written, even when it looks like a mistake of the secretary (clock \
times that jump, a wrong score, a missing code). Never correct, reorder, merge or invent anything: \
the consistency of the sheet is checked later.
- Use null for a cell that is blank or that you cannot read. Do not guess.
- Typical handwriting confusions: 1 and 7, 4 and 9, 3 and 5, 0 and 6. Compare with how the same \
person writes these digits elsewhere on the sheet.

1. HEADER (ДЕТАЛІ ГРИ) -> `header`
- `game_number` (№ ГРИ), `venue` (БАСЕЙН), `date` (ДАТА), `time` (ЧАС), as written.
- `white_team_name`: team of the LEFT roster (Білі шапочки). `blue_team_name`: team of the RIGHT \
roster (Сині шапочки). Keep the original spelling and alphabet.

2. ROSTER TABLES -> `rosters.white` and `rosters.blue`
- LEFT table: Білі шапочки = White caps. RIGHT table: Сині шапочки = Blue caps. Rows are the caps \
01 to 15. Return one `players` entry per row that has a player name or any mark.
- `cap_number` (№), `player_name` (Гравець, as written), `participated` (У: true when marked).
- `foul_marks` (Фоли): one item per personal foul mark, left to right: "X" = exclusion, "П" = \
penalty, "CIRCLED_X" = an X inside a circle (disqualification), "ВЗ", "БЗ" or "ЧК" when these \
letters are written, "UNKNOWN" for an illegible mark. Empty list when there is no mark.
- Disqualified players (ВЗ, БЗ or a 3rd foul) are marked in different ways. The secretary may draw \
one large oval around all 3 boxes of the player's Фоли row, not only around a single X, or pad the \
remaining boxes with X up to XXX. When a large oval wraps the entire Фоли row around fewer than 3 \
marks, return the last mark, and only the last one, as "CIRCLED_X": two X marks inside an oval are \
["X", "CIRCLED_X"]. Return padded X marks as they are written.
- `goals_by_period` (Голи по періодах): exactly {periods} integers for the columns 1 to {periods}, \
each the number of tally marks in the cell. A blank cell is 0; null only when it is illegible.
- Secretaries write thin vertical tally strokes (|) VERY CLOSE (2-4 px) to the left vertical \
gridline of the narrow columns 1 to {periods}, to leave space for more goals. Inspect the left \
inside edge of every cell on the zoomed roster images. A stroke hugging the left border is a goal \
of THAT cell: never mistake it for the gridline and never shift it to an adjacent period.
- `total_goals_by_period` (ВСЬОГО): the team's written goal totals per period, exactly {periods} \
values, null for blank cells. Copy them, do not add the tallies up yourself.

3. CHRONOLOGICAL TABLE (center, ПРОТОКОЛ ГРИ) -> `events`
- It consists of two side-by-side blocks of 5 columns each: Час, Гравець, Колір, Дія, Рахунок. \
Read the LEFT block from top to bottom first, then the RIGHT block from top to bottom.
- Rows crossed by hatched diagonal bars (////////) separate the periods. They are not events: \
start with `period_number` 1 and add 1 after every separator. A period may continue from the \
bottom of the left block to the top of the right block.
- Include EVERY handwritten row, also cramped rows squeezed in at or below the bottom border. \
Skip only completely empty rows.
- Several cramped lines may share one printed cell or continue below the bottom border. Separate \
them carefully, one event per handwritten line, and never invent a missing row.
- In cramped rows check the color letter (Б or С) and the digits that are easily confused (3 and \
5, 1 and 4, 2 and 4) against the same writer's other letters and digits. The countdown of the \
neighbouring rows may only decide between two readings of an unclear digit, never change a clear \
one.
- `clock` (Час): countdown time formatted as "M:SS".
- `cap_number` (Гравець): 1 to 15. A timeout has a dot (•) instead of a number: use null.
- `cap_color` (Колір): "white" for Б, "blue" for С.
- `action_code` (Дія), exactly one of:
  "Г" = goal
  "В" = exclusion
  "ВЗ" = exclusion with substitution (disqualification)
  "БЗ" = exclusion without substitution (disqualification)
  "ЧК" = red card
  "П" = penalty foul, written for the player who committed it
  "НР" = penalty shot that was not scored; it directly follows its "П" row at the same clock time
  "ТА" = timeout (team event, cap written as •)
  "ЖК" = yellow card
  "UNKNOWN" = the cell is blank or illegible. Never infer the code from the other cells.
- `running_score` (Рахунок): ALWAYS White-Blue, the left number is White and the right number is \
Blue, whichever team scored. Format "W-B", for example "1-0", "0-1" or "18-11". Null when blank.
- Penalty shootout rows after the last period, if any, get `period_number` {shootout_period}.

4. RESULT TABLE (РЕЗУЛЬТАТ, bottom left) -> `score_summary.white` and `score_summary.blue`
- `goals_by_period`: exactly {periods} values for the columns 1 to {periods}, null when blank.
- `shootout_goals`: column п, null when blank or crossed out. `total_goals`: column ЗАГ.
- `timeout_periods` (ТАЙМ-АУТ): the period number of every timeout marked in the team's OWN box. \
There are two boxes, one per team:
  The BOTTOM-LEFT ТАЙМ-АУТ box (below the White roster, right side of РЕЗУЛЬТАТ) belongs to White: \
`score_summary.white.timeout_periods`.
  The BOTTOM-RIGHT ТАЙМ-АУТ box (below the Blue roster, right side of ПІДПИСИ) belongs to Blue: \
`score_summary.blue.timeout_periods`.
  The row 1 2 3 4 is the period header, not a mark. The marks (X) are written in the squares \
directly underneath. When a team takes two timeouts in the same period, the second X may be \
written directly BELOW THE BOTTOM BORDER of the box, under that period column: repeat the period \
number, for example [4, 4].
  Empty list when nothing is marked.
- Copy the written numbers, do not calculate them.
"""


def build_protocol_prompt(periods_count: int, period_duration_minutes: int) -> str:
    """Build the extraction prompt for one protocol image.

    Team and player names of the snapshot are deliberately left out: the validator uses the names
    read from the sheet as independent evidence for the cap color mapping.

    Args:
        periods_count: Number of regular periods of the match.
        period_duration_minutes: Nominal period duration, the start value of the countdown clock.

    Returns:
        The full prompt text.
    """
    return _PROMPT_TEMPLATE.format(
        periods=periods_count,
        minutes=period_duration_minutes,
        shootout_period=periods_count + 1,
    )


def build_protocol_response_schema(types_module: Any) -> Any:
    """Build the default-free Gemini response schema of a protocol extraction.

    Args:
        types_module: The ``google.genai.types`` module.

    Returns:
        A ``types.Schema`` whose properties match ``RawProtocolExtraction``.
    """
    fields = _SchemaFields(types_module)
    return fields.obj(
        header=fields.obj(
            game_number=fields.text(),
            white_team_name=fields.text(),
            blue_team_name=fields.text(),
            venue=fields.text(),
            date=fields.text(),
            time=fields.text(),
        ),
        rosters=fields.obj(white=_roster_schema(fields), blue=_roster_schema(fields)),
        events=fields.array(_event_schema(fields)),
        score_summary=fields.obj(white=_team_score_schema(fields), blue=_team_score_schema(fields)),
    )


class _SchemaFields:
    """Small factory of ``types.Schema`` nodes; every object property is required."""

    def __init__(self, types_module: Any) -> None:
        self._schema = types_module.Schema
        self._type = types_module.Type

    def text(self) -> Any:
        return self._schema(type=self._type.STRING, nullable=True)

    def choice(self, values: list[str], *, nullable: bool = False) -> Any:
        if nullable:
            return self._schema(type=self._type.STRING, enum=values, nullable=True)
        return self._schema(type=self._type.STRING, enum=values)

    def integer(self) -> Any:
        return self._schema(type=self._type.INTEGER)

    def optional_integer(self) -> Any:
        return self._schema(type=self._type.INTEGER, nullable=True)

    def optional_boolean(self) -> Any:
        return self._schema(type=self._type.BOOLEAN, nullable=True)

    def array(self, items: Any) -> Any:
        return self._schema(type=self._type.ARRAY, items=items)

    def obj(self, **properties: Any) -> Any:
        return self._schema(
            type=self._type.OBJECT, properties=properties, required=list(properties)
        )


def _event_schema(fields: _SchemaFields) -> Any:
    return fields.obj(
        period_number=fields.integer(),
        clock=fields.text(),
        cap_number=fields.optional_integer(),
        cap_color=fields.choice(list(CAP_COLORS), nullable=True),
        action_code=fields.choice([code.value for code in ProtocolActionCode]),
        running_score=fields.text(),
    )


def _roster_schema(fields: _SchemaFields) -> Any:
    player = fields.obj(
        cap_number=fields.integer(),
        player_name=fields.text(),
        participated=fields.optional_boolean(),
        foul_marks=fields.array(fields.choice([mark.value for mark in ProtocolFoulMark])),
        goals_by_period=fields.array(fields.optional_integer()),
    )
    return fields.obj(
        players=fields.array(player),
        total_goals_by_period=fields.array(fields.optional_integer()),
    )


def _team_score_schema(fields: _SchemaFields) -> Any:
    return fields.obj(
        goals_by_period=fields.array(fields.optional_integer()),
        shootout_goals=fields.optional_integer(),
        total_goals=fields.optional_integer(),
        timeout_periods=fields.array(fields.integer()),
    )
