"""Up-front estimate of the verifier's clip seconds, tokens and cost for one job (#181).

The per-role clip windows (#181) make goal, possession, ``PeriodStart`` and ``StoppageEnd`` clips
longer. Before the verifier runs, the pipeline estimates the extra clip seconds and the estimated
cost, logs them, and warns when they would not fit the job's Gemini budget (#171 breakers).

Token rates are calibrated on the v3 full-match run (``gemini-4-hydrogen``, 4 fps clips): 27
verifier calls for 108 clips of 5 s cost 220,604 prompt tokens and 39,257 output (answer plus
thinking) tokens, i.e. about 350 prompt tokens per clip second plus 1,200 per call, and about
1,500 output tokens per call.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.sport.profile import (
    DEFAULT_ANCHOR_CLIP_WINDOW,
    DEFAULT_EVENT_CLIP_WINDOW,
    ClipWindow,
    SportProfile,
)
from video_analyzer.usage import estimate_stage_cost
from video_analyzer.verifier.clip_items import build_items, select_items

PROMPT_TOKENS_PER_CLIP_SEC: int = 350
PROMPT_TOKENS_PER_CALL: int = 1_200
OUTPUT_TOKENS_PER_CALL: int = 1_500


@dataclass(frozen=True, slots=True)
class ClipBudgetEstimate:
    """Estimated verifier load of one job.

    Attributes:
        anchor_count: Anchors sent to the verifier.
        event_count: Events sent to the verifier.
        call_count: Gemini calls (anchors and events are batched separately).
        clip_sec: Total clip seconds with the per-role windows.
        baseline_clip_sec: Total clip seconds with the generic (pre-#181) windows.
        prompt_tokens: Estimated prompt tokens.
        output_tokens: Estimated output tokens (answer plus thinking).
        cost_usd: Estimated cost, or ``None`` when the model has no configured pricing.
    """

    anchor_count: int
    event_count: int
    call_count: int
    clip_sec: float
    baseline_clip_sec: float
    prompt_tokens: int
    output_tokens: int
    cost_usd: float | None

    @property
    def extra_clip_sec(self) -> float:
        return round(self.clip_sec - self.baseline_clip_sec, 3)

    def fits(self, remaining_budget_usd: float | None) -> bool:
        """True when the estimate fits the remaining budget (unknown cost or no budget fits)."""
        if remaining_budget_usd is None or self.cost_usd is None:
            return True
        return self.cost_usd <= remaining_budget_usd

    def describe(self, remaining_budget_usd: float | None) -> str:
        cost = "unpriced" if self.cost_usd is None else f"${self.cost_usd:.4f}"
        budget = "unlimited" if remaining_budget_usd is None else f"${remaining_budget_usd:.4f}"
        return (
            f"Verifier clip budget: {self.anchor_count} anchor(s) + {self.event_count} event(s) "
            f"in {self.call_count} call(s), {self.clip_sec:.1f} clip seconds "
            f"({self.extra_clip_sec:+.1f}s vs {self.baseline_clip_sec:.1f}s with generic "
            f"windows), ~{self.prompt_tokens} prompt + ~{self.output_tokens} output tokens, "
            f"estimated {cost} of a remaining {budget} budget."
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
) -> ClipBudgetEstimate:
    """Estimate the verifier load for the candidates the verifier would actually send."""
    selected, _ = select_items(
        build_items(profile, events, anchors, duration_sec), max(1, max_candidates)
    )
    anchor_items = [item for item in selected if item.is_anchor]
    event_items = [item for item in selected if not item.is_anchor]
    batch = max(1, batch_size)
    calls = math.ceil(len(anchor_items) / batch) + math.ceil(len(event_items) / batch)
    clip_sec = sum(_length(item.window) for item in selected)
    baseline = len(anchor_items) * _length(DEFAULT_ANCHOR_CLIP_WINDOW) + len(event_items) * _length(
        DEFAULT_EVENT_CLIP_WINDOW
    )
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
    return ClipBudgetEstimate(
        anchor_count=len(anchor_items),
        event_count=len(event_items),
        call_count=calls,
        clip_sec=round(clip_sec, 3),
        baseline_clip_sec=round(baseline, 3),
        prompt_tokens=prompt_tokens,
        output_tokens=output_tokens,
        cost_usd=estimate_stage_cost(model_name, usage, pricing_table).total_cost_usd,
    )


def _length(window: ClipWindow) -> float:
    return window.pre_sec + window.post_sec
