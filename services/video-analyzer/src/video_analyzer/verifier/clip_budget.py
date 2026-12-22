"""Up-front estimate of the verifier's clip seconds, tokens and cost for one job (#181, #182).

The per-role clip windows (#181) make goal, possession, ``PeriodStart``, ``StoppageStart`` (#211)
and ``StoppageEnd`` clips longer, and the goal back-tracking clips (#182) add one clip per goal.
Before the verifier runs, the pipeline estimates the clip seconds and the cost, logs them (with
the per-anchor-type window deltas), and warns when they would not fit the job's Gemini budget
(#171 breakers).

Token rates are calibrated on the v3 full-match run (``gemini-4-hydrogen``, 4 fps clips): 27
verifier calls for 108 clips of 5 s cost 220,604 prompt tokens and 39,257 output (answer plus
thinking) tokens, i.e. about 350 prompt tokens per clip second plus 1,200 per call, and about
1,500 output tokens per call. The fast verifier tier (#265) is estimated with the same token
rates and priced at its own model.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from video_analyzer.config import distinct_fast_model
from video_analyzer.pass1.models import (
    LabelConflictGroup,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.schemas.draft import GeminiTokenUsage, TimeAnchorType
from video_analyzer.sport.profile import (
    DEFAULT_ANCHOR_CLIP_WINDOW,
    DEFAULT_EVENT_CLIP_WINDOW,
    ClipWindow,
    SportProfile,
)
from video_analyzer.usage import estimate_stage_cost
from video_analyzer.verifier.clip_items import (
    ClipItem,
    build_items,
    select_items,
    split_by_tier,
)
from video_analyzer.verifier.goal_backtrack import count_backtrack_goals

PROMPT_TOKENS_PER_CLIP_SEC: int = 350
PROMPT_TOKENS_PER_CALL: int = 1_200
OUTPUT_TOKENS_PER_CALL: int = 1_500
_USD_DECIMALS: int = 6


def _fits(cost_usd: float | None, remaining_budget_usd: float | None) -> bool:
    """True when ``cost_usd`` fits the remaining budget (unknown cost or no budget fits)."""
    if remaining_budget_usd is None or cost_usd is None:
        return True
    return cost_usd <= remaining_budget_usd


def _format_cost(cost_usd: float | None) -> str:
    return "unpriced" if cost_usd is None else f"${cost_usd:.4f}"


def _format_budget(remaining_budget_usd: float | None) -> str:
    return "unlimited" if remaining_budget_usd is None else f"${remaining_budget_usd:.4f}"


@dataclass(frozen=True, slots=True)
class BacktrackBudgetEstimate:
    """Estimated load of the goal back-tracking clips (#182).

    Attributes:
        clip_count: Back-tracking clips (one per goal).
        call_count: Gemini calls.
        clip_sec: Total clip seconds.
        prompt_tokens: Estimated prompt tokens.
        output_tokens: Estimated output tokens (answer plus thinking).
        cost_usd: Estimated cost, or ``None`` when the model has no configured pricing.
    """

    clip_count: int
    call_count: int
    clip_sec: float
    prompt_tokens: int
    output_tokens: int
    cost_usd: float | None

    def fits(self, remaining_budget_usd: float | None) -> bool:
        """True when the estimate fits the remaining budget (unknown cost or no budget fits)."""
        return _fits(self.cost_usd, remaining_budget_usd)

    def summary(self) -> str:
        """Clips, calls, seconds, tokens and cost, without the budget."""
        return (
            f"{self.clip_count} goal back-tracking clip(s) in {self.call_count} call(s), "
            f"{self.clip_sec:.1f} clip seconds, ~{self.prompt_tokens} prompt + "
            f"~{self.output_tokens} output tokens, estimated {_format_cost(self.cost_usd)}"
        )

    def describe(self, remaining_budget_usd: float | None) -> str:
        return (
            f"Goal back-tracking budget: {self.summary()} of a remaining "
            f"{_format_budget(remaining_budget_usd)} budget."
        )


@dataclass(frozen=True, slots=True)
class AnchorWindowDelta:
    """Extra clip seconds of one anchor type against the generic anchor window.

    Attributes:
        anchor_type: The anchor type.
        clip_count: Clips of that type sent to the verifier.
        extra_sec_per_clip: Seconds each clip adds to the generic window.
    """

    anchor_type: TimeAnchorType
    clip_count: int
    extra_sec_per_clip: float

    @property
    def extra_clip_sec(self) -> float:
        return round(self.clip_count * self.extra_sec_per_clip, 3)

    def describe(self) -> str:
        return (
            f"{self.anchor_type.value} {self.clip_count} x {self.extra_sec_per_clip:+.1f}s = "
            f"{self.extra_clip_sec:+.1f}s"
        )


@dataclass(frozen=True, slots=True)
class ClipBudgetEstimate:
    """Estimated verifier load of one job.

    Attributes:
        anchor_count: Anchors sent to the verifier.
        event_count: Events sent to the verifier.
        call_count: Gemini calls (anchors and events, and the verifier tiers, are batched
            separately).
        clip_sec: Total clip seconds with the per-role windows.
        baseline_clip_sec: Total clip seconds with the generic (pre-#181) windows.
        prompt_tokens: Estimated prompt tokens.
        output_tokens: Estimated output tokens (answer plus thinking).
        cost_usd: Estimated cost, or ``None`` when a used model has no configured pricing.
        backtrack: Goal back-tracking clips on top (``None``: none expected); an upper bound,
            since verification may still drop goals.
        anchor_deltas: Per anchor type with a non-generic window, the clip seconds it adds
            (for example the longer ``StoppageStart`` clips of #211).
    """

    anchor_count: int
    event_count: int
    call_count: int
    clip_sec: float
    baseline_clip_sec: float
    prompt_tokens: int
    output_tokens: int
    cost_usd: float | None
    backtrack: BacktrackBudgetEstimate | None = None
    anchor_deltas: tuple[AnchorWindowDelta, ...] = ()

    def anchor_delta(self, anchor_type: TimeAnchorType) -> AnchorWindowDelta | None:
        """The delta of ``anchor_type``, or ``None`` when it uses the generic window."""
        return next((item for item in self.anchor_deltas if item.anchor_type == anchor_type), None)

    @property
    def extra_clip_sec(self) -> float:
        return round(self.clip_sec - self.baseline_clip_sec, 3)

    @property
    def total_cost_usd(self) -> float | None:
        """Verification plus back-tracking cost (``None`` when either is unpriced)."""
        if self.backtrack is None:
            return self.cost_usd
        if self.cost_usd is None or self.backtrack.cost_usd is None:
            return None
        return round(self.cost_usd + self.backtrack.cost_usd, _USD_DECIMALS)

    def fits(self, remaining_budget_usd: float | None) -> bool:
        """True when the total estimate fits the remaining budget."""
        return _fits(self.total_cost_usd, remaining_budget_usd)

    def describe(self, remaining_budget_usd: float | None) -> str:
        backtrack = "" if self.backtrack is None else f" Plus {self.backtrack.summary()}."
        deltas = (
            " Anchor window deltas: "
            + "; ".join(item.describe() for item in self.anchor_deltas)
            + "."
            if self.anchor_deltas
            else ""
        )
        return (
            f"Verifier clip budget: {self.anchor_count} anchor(s) + {self.event_count} event(s) "
            f"in {self.call_count} call(s), {self.clip_sec:.1f} clip seconds "
            f"({self.extra_clip_sec:+.1f}s vs {self.baseline_clip_sec:.1f}s with generic "
            f"windows), ~{self.prompt_tokens} prompt + ~{self.output_tokens} output tokens, "
            f"estimated {_format_cost(self.cost_usd)} of a remaining "
            f"{_format_budget(remaining_budget_usd)} budget.{deltas}{backtrack}"
        )


@dataclass(frozen=True, slots=True)
class _TokenCost:
    prompt_tokens: int
    output_tokens: int
    cost_usd: float | None


def _token_cost(
    clip_sec: float, calls: int, model_name: str, pricing_table: Mapping[str, Mapping[str, float]]
) -> _TokenCost:
    prompt_tokens = math.ceil(clip_sec * PROMPT_TOKENS_PER_CLIP_SEC) + calls * (
        PROMPT_TOKENS_PER_CALL
    )
    output_tokens = calls * OUTPUT_TOKENS_PER_CALL
    usage = GeminiTokenUsage(
        call_count=calls,
        prompt_tokens=prompt_tokens,
        candidates_tokens=output_tokens,
        thoughts_tokens=0,
        total_tokens=prompt_tokens + output_tokens,
    )
    cost = estimate_stage_cost(model_name, usage, pricing_table).total_cost_usd
    return _TokenCost(prompt_tokens, output_tokens, cost)


@dataclass(frozen=True, slots=True)
class _TierLoad:
    """Clips one verifier model is expected to judge."""

    model_name: str
    items: list[ClipItem]

    def call_count(self, batch_size: int) -> int:
        """Calls needed: anchors and events are verified in separate phases, so never share one."""
        anchors = sum(1 for item in self.items if item.is_anchor)
        events = len(self.items) - anchors
        return math.ceil(anchors / batch_size) + math.ceil(events / batch_size)

    def clip_sec(self) -> float:
        return sum(_length(item.window) for item in self.items)


def _tier_loads(
    selected: list[ClipItem],
    profile: SportProfile,
    model_name: str,
    fast_model_name: str | None,
    conflict_groups: Sequence[LabelConflictGroup],
) -> list[_TierLoad]:
    """The load of every tier that receives clips; one load when no fast tier is active."""
    fast_model = distinct_fast_model(fast_model_name, model_name)
    if fast_model is None or not selected:
        return [_TierLoad(model_name, selected)]
    strong, fast = split_by_tier(selected, profile, conflict_groups)
    loads = (_TierLoad(model_name, strong), _TierLoad(fast_model, fast))
    return [load for load in loads if load.items]


def _sum_token_costs(costs: Sequence[_TokenCost]) -> _TokenCost:
    """Add up token costs; the total is unpriced when any part is."""
    amounts = [cost.cost_usd for cost in costs if cost.cost_usd is not None]
    return _TokenCost(
        prompt_tokens=sum(cost.prompt_tokens for cost in costs),
        output_tokens=sum(cost.output_tokens for cost in costs),
        cost_usd=round(sum(amounts), _USD_DECIMALS) if len(amounts) == len(costs) else None,
    )


def estimate_backtrack_budget(
    profile: SportProfile,
    clip_count: int,
    *,
    batch_size: int,
    model_name: str,
    pricing_table: Mapping[str, Mapping[str, float]],
) -> BacktrackBudgetEstimate | None:
    """Estimate ``clip_count`` goal back-tracking clips (``None`` when disabled or zero)."""
    window = profile.goal_backtrack_window
    if window is None or clip_count <= 0:
        return None
    calls = math.ceil(clip_count / max(1, batch_size))
    clip_sec = clip_count * _length(window)
    tokens = _token_cost(clip_sec, calls, model_name, pricing_table)
    return BacktrackBudgetEstimate(
        clip_count=clip_count,
        call_count=calls,
        clip_sec=round(clip_sec, 3),
        prompt_tokens=tokens.prompt_tokens,
        output_tokens=tokens.output_tokens,
        cost_usd=tokens.cost_usd,
    )


def estimate_clip_budget(
    profile: SportProfile,
    events: Sequence[Pass1EventCandidate],
    anchors: Sequence[Pass1AnchorCandidate],
    *,
    max_candidates: int,
    batch_size: int,
    model_name: str,
    pricing_table: Mapping[str, Mapping[str, float]],
    duration_sec: float | None = None,
    fast_model_name: str | None = None,
    conflict_groups: Sequence[LabelConflictGroup] = (),
) -> ClipBudgetEstimate:
    """Estimate the verifier load for the candidates the verifier would actually send.

    Args:
        profile: Supplies the clip windows and the goal events.
        events: Event candidates.
        anchors: Anchor candidates.
        max_candidates: Candidate cap of the verifier.
        batch_size: Clips per Gemini call.
        model_name: Verifier model; the strong tier when a fast one is active.
        pricing_table: USD rates per 1M tokens by model.
        duration_sec: Video duration, when known.
        fast_model_name: Fast-tier model. When it names a second model, the clips are routed and
            priced per tier exactly as the verifier does; goal back-tracking stays on
            ``model_name``.
        conflict_groups: Pass 1 label-conflict groups, whose members need the strong tier.
    """
    selected, _ = select_items(
        build_items(profile, events, anchors, duration_sec), max(1, max_candidates)
    )
    anchor_items = [item for item in selected if item.is_anchor]
    event_items = [item for item in selected if not item.is_anchor]
    batch = max(1, batch_size)
    loads = _tier_loads(selected, profile, model_name, fast_model_name, conflict_groups)
    baseline = len(anchor_items) * _length(DEFAULT_ANCHOR_CLIP_WINDOW) + len(event_items) * _length(
        DEFAULT_EVENT_CLIP_WINDOW
    )
    tokens = _sum_token_costs(
        [
            _token_cost(load.clip_sec(), load.call_count(batch), load.model_name, pricing_table)
            for load in loads
        ]
    )
    return ClipBudgetEstimate(
        anchor_count=len(anchor_items),
        event_count=len(event_items),
        call_count=sum(load.call_count(batch) for load in loads),
        clip_sec=round(sum(load.clip_sec() for load in loads), 3),
        baseline_clip_sec=round(baseline, 3),
        prompt_tokens=tokens.prompt_tokens,
        output_tokens=tokens.output_tokens,
        cost_usd=tokens.cost_usd,
        backtrack=estimate_backtrack_budget(
            profile,
            count_backtrack_goals(profile, events),
            batch_size=batch,
            model_name=model_name,
            pricing_table=pricing_table,
        ),
        anchor_deltas=_anchor_deltas(anchor_items),
    )


def _anchor_deltas(anchor_items: Sequence[ClipItem]) -> tuple[AnchorWindowDelta, ...]:
    """Per anchor type (in enum order), the clips whose window differs from the generic one."""
    generic = _length(DEFAULT_ANCHOR_CLIP_WINDOW)
    deltas: list[AnchorWindowDelta] = []
    for anchor_type in TimeAnchorType:
        lengths = [
            _length(item.window)
            for item in anchor_items
            if item.anchor is not None and item.anchor.type == anchor_type
        ]
        if lengths and not math.isclose(lengths[0], generic):
            deltas.append(
                AnchorWindowDelta(anchor_type, len(lengths), round(lengths[0] - generic, 3))
            )
    return tuple(deltas)


def _length(window: ClipWindow) -> float:
    return window.pre_sec + window.post_sec
