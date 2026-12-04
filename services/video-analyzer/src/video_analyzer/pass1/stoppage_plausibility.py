"""Duration plausibility of stoppage pairs and recovery of stoppages that lost their end.

Pass 1 times a ``StoppageEnd`` from an ambiguous "restart whistle" cue, so a pair can be far too
short: either the whole pair is fake (no real stoppage happened) or the end fired early. Duration
alone cannot tell a fake pair from a real start with a fake end, but the verifier can, so:

* After verification, a ``StoppageStart`` whose end was dropped is kept and closed with an
  inferred end (:func:`close_orphaned_stoppage_starts`) instead of being pruned.
* After period segmentation, pairs shorter than the sport's minimum are dropped and pairs below
  the suspect duration are flagged (:func:`enforce_stoppage_plausibility`).

Both steps only ever remove stoppage time or close a stoppage before the next anchor, so a period
can never lose all of its active play time.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.pass1.stoppage_pruning import superseded_stoppage_starts
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import SportProfile

STOPPAGE_TOO_SHORT: str = "STOPPAGE_TOO_SHORT"
STOPPAGE_END_POSSIBLY_EARLY: str = "STOPPAGE_END_POSSIBLY_EARLY"
STOPPAGE_END_INFERRED: str = "STOPPAGE_END_INFERRED"

_INFERRED_END_CONFIDENCE: float = 0.5
# An inferred end stays this far before the next anchor of its period.
_INFERRED_END_GAP_SEC: float = 0.5
_TIME_DECIMALS: int = 3
_BOUNDARY_TYPES: frozenset[TimeAnchorType] = frozenset(
    {TimeAnchorType.PERIOD_START, TimeAnchorType.PERIOD_END}
)
_STOPPAGE_TYPES: frozenset[TimeAnchorType] = frozenset(
    {TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END}
)


@dataclass(frozen=True, slots=True)
class StoppageRules:
    """Sport-specific stoppage duration limits (a zero value disables its rule).

    Attributes:
        min_stoppage_sec: Pairs shorter than this are dropped.
        suspect_stoppage_sec: Pairs shorter than this get a possibly-early end flag.
        inferred_stoppage_sec: Duration given to a stoppage whose end was dropped.
    """

    min_stoppage_sec: float = 0.0
    suspect_stoppage_sec: float = 0.0
    inferred_stoppage_sec: float = 0.0

    @classmethod
    def for_profile(cls, profile: SportProfile) -> StoppageRules:
        """Read the limits of ``profile``."""
        return cls(
            min_stoppage_sec=profile.min_stoppage_sec,
            suspect_stoppage_sec=profile.suspect_stoppage_sec,
            inferred_stoppage_sec=profile.inferred_stoppage_sec,
        )


@dataclass(slots=True)
class StoppagePlausibilityResult:
    """Anchors after the duration rules, plus the decisions behind them."""

    anchors: list[Pass1AnchorCandidate]
    warnings: list[str] = field(default_factory=list)
    dropped: list[Pass1AnchorCandidate] = field(default_factory=list)
    flagged: list[Pass1AnchorCandidate] = field(default_factory=list)


# ------------------------------------------------------------------------------------------
# Duration plausibility (after period segmentation)
# ------------------------------------------------------------------------------------------


def enforce_stoppage_plausibility(
    anchors: Sequence[Pass1AnchorCandidate], rules: StoppageRules
) -> StoppagePlausibilityResult:
    """Drop implausibly short stoppage pairs and flag pairs whose end may be early.

    A pair is a ``StoppageStart`` directly followed by a ``StoppageEnd`` of the same period.
    Pairs shorter than ``min_stoppage_sec`` are removed (``STOPPAGE_TOO_SHORT``); pairs shorter
    than ``suspect_stoppage_sec`` are kept with the end flagged for review
    (``STOPPAGE_END_POSSIBLY_EARLY``). Input order is preserved.
    """
    result = StoppagePlausibilityResult(anchors=list(anchors))
    for start, end in _stoppage_pairs(anchors):
        duration = round(end.video_time_sec - start.video_time_sec, _TIME_DECIMALS)
        if duration < rules.min_stoppage_sec:
            _drop_pair(result, start, end, duration, rules.min_stoppage_sec)
        elif duration < rules.suspect_stoppage_sec:
            _flag_pair(result, start, end, duration, rules.suspect_stoppage_sec)
    dropped = {id(anchor) for anchor in result.dropped}
    result.anchors = [anchor for anchor in result.anchors if id(anchor) not in dropped]
    return result


def possibly_early_stoppage_ends(
    anchors: Sequence[Pass1AnchorCandidate], rules: StoppageRules
) -> list[Pass1AnchorCandidate]:
    """Ends of the pairs shorter than ``suspect_stoppage_sec`` (the ones #177 flags or drops).

    The verifier always receives these ends, even above its candidate cap, so it can re-time
    an end that fired early before the duration rules run.
    """
    return [
        end
        for start, end in _stoppage_pairs(anchors)
        if round(end.video_time_sec - start.video_time_sec, _TIME_DECIMALS)
        < rules.suspect_stoppage_sec
    ]


def _stoppage_pairs(
    anchors: Sequence[Pass1AnchorCandidate],
) -> Iterator[tuple[Pass1AnchorCandidate, Pass1AnchorCandidate]]:
    by_period: dict[int, list[Pass1AnchorCandidate]] = defaultdict(list)
    for anchor in anchors:
        if anchor.type in _STOPPAGE_TYPES:
            by_period[anchor.period_number].append(anchor)
    for number in sorted(by_period):
        ordered = sorted(by_period[number], key=lambda a: (a.video_time_sec, a.type.value))
        for current, following in zip(ordered, ordered[1:], strict=False):
            if (
                current.type == TimeAnchorType.STOPPAGE_START
                and following.type == TimeAnchorType.STOPPAGE_END
            ):
                yield current, following


def _drop_pair(
    result: StoppagePlausibilityResult,
    start: Pass1AnchorCandidate,
    end: Pass1AnchorCandidate,
    duration: float,
    limit: float,
) -> None:
    result.dropped.extend((start, end))
    result.warnings.append(
        f"{STOPPAGE_TOO_SHORT}: dropped stoppage {start.video_time_sec}s-{end.video_time_sec}s "
        f"(period {start.period_number}): {duration}s is shorter than the {limit}s minimum."
    )


def _flag_pair(
    result: StoppagePlausibilityResult,
    start: Pass1AnchorCandidate,
    end: Pass1AnchorCandidate,
    duration: float,
    limit: float,
) -> None:
    end.needs_review = True
    end.add_evidence_note(
        f"{STOPPAGE_END_POSSIBLY_EARLY}: stoppage lasted {duration}s (< {limit}s)."
    )
    result.flagged.append(end)
    result.warnings.append(
        f"{STOPPAGE_END_POSSIBLY_EARLY}: stoppage {start.video_time_sec}s-"
        f"{end.video_time_sec}s (period {start.period_number}) lasted {duration}s, under "
        f"{limit}s; its end was flagged for review."
    )


# ------------------------------------------------------------------------------------------
# Stoppages that lost their end (after verification)
# ------------------------------------------------------------------------------------------


def close_orphaned_stoppage_starts(
    anchors: Sequence[Pass1AnchorCandidate],
    rules: StoppageRules,
    dropped_ends: Sequence[Pass1AnchorCandidate] = (),
) -> tuple[list[Pass1AnchorCandidate], list[str]]:
    """Keep a ``StoppageStart`` that lost its end, closing it with an inferred end.

    A start lost its end when it is superseded by a later start of its period, or when it is the
    period's trailing start and one of ``dropped_ends`` (ends removed by verification) followed
    it. A trailing start without a dropped end, or any trailing start when inference is
    disabled, is left open: the stoppage may run to the end of the footage. The inferred end
    sits ``inferred_stoppage_sec`` after the start, but always before the next anchor of the
    period and the next period boundary. A start is still removed when it is contradicted: no
    stoppage of at least ``min_stoppage_sec`` fits there (a superseded start is also removed
    when inference is disabled, as before).

    Returns:
        The anchors (input order, inferred ends appended) and one warning per decision.
    """
    kept = list(anchors)
    warnings: list[str] = []
    contradicted: set[int] = set()
    orphans = superseded_stoppage_starts(anchors)
    if rules.inferred_stoppage_sec > 0.0:
        # Without inference a trailing start stays open, as before (neutral profile).
        orphans += _trailing_starts_with_dropped_end(anchors, dropped_ends)
    for start in orphans:
        end_sec = _inferred_end_sec(start, anchors, rules)
        if end_sec is None:
            contradicted.add(id(start))
            warnings.append(
                f"Removed unpaired StoppageStart at {start.video_time_sec}s (period "
                f"{start.period_number}): its end was dropped and no plausible stoppage fits "
                "before the next anchor."
            )
            continue
        kept.append(_inferred_end(start, end_sec))
        warnings.append(
            f"{STOPPAGE_END_INFERRED}: kept StoppageStart at {start.video_time_sec}s (period "
            f"{start.period_number}) whose end was dropped; inferred its end at {end_sec}s and "
            "flagged both for review."
        )
    return [anchor for anchor in kept if id(anchor) not in contradicted], warnings


def _trailing_starts_with_dropped_end(
    anchors: Sequence[Pass1AnchorCandidate], dropped_ends: Sequence[Pass1AnchorCandidate]
) -> list[Pass1AnchorCandidate]:
    """Last stoppage anchor of each period when it is a start followed by a dropped end."""
    last_by_period: dict[int, Pass1AnchorCandidate] = {}
    for anchor in sorted(anchors, key=lambda a: (a.video_time_sec, a.type.value)):
        if anchor.type in _STOPPAGE_TYPES:
            last_by_period[anchor.period_number] = anchor
    return [
        last
        for last in last_by_period.values()
        if last.type == TimeAnchorType.STOPPAGE_START
        and any(
            end.period_number == last.period_number and end.video_time_sec > last.video_time_sec
            for end in dropped_ends
        )
    ]


def _inferred_end_sec(
    start: Pass1AnchorCandidate,
    anchors: Sequence[Pass1AnchorCandidate],
    rules: StoppageRules,
) -> float | None:
    """End time for ``start``, capped before the next anchor of its period and before the next
    period boundary of any period (a missing ``PeriodEnd`` must not let it cross into the next
    period); ``None`` when no plausible stoppage fits."""
    if rules.inferred_stoppage_sec <= 0.0:
        return None
    following = (
        anchor.video_time_sec
        for anchor in anchors
        if anchor.video_time_sec > start.video_time_sec
        and (anchor.period_number == start.period_number or anchor.type in _BOUNDARY_TYPES)
    )
    limit = min(following, default=float("inf")) - _INFERRED_END_GAP_SEC
    end_sec = round(min(start.video_time_sec + rules.inferred_stoppage_sec, limit), _TIME_DECIMALS)
    shortest = max(rules.min_stoppage_sec, 0.0)
    if end_sec - start.video_time_sec < shortest or end_sec <= start.video_time_sec:
        return None
    return end_sec


def _inferred_end(start: Pass1AnchorCandidate, end_sec: float) -> Pass1AnchorCandidate:
    start.needs_review = True
    start.add_evidence_note(f"{STOPPAGE_END_INFERRED}: its StoppageEnd was dropped.")
    return Pass1AnchorCandidate(
        video_time_sec=end_sec,
        period_number=start.period_number,
        type=TimeAnchorType.STOPPAGE_END,
        confidence=_INFERRED_END_CONFIDENCE,
        needs_review=True,
        evidence=(
            f"{STOPPAGE_END_INFERRED}: inferred for the StoppageStart at "
            f"{start.video_time_sec}s whose end was dropped."
        ),
    )
