"""Strict pre-call cost guard of the cap-OCR benchmark (#209).

``--max-cost`` is enforced *before* every Gemini call: the guard adds a conservative estimate of
the next call to the money already spent and refuses to issue the call when the sum would pass
the ceiling. Spend is the sum of real per-call costs from each response's ``usage_metadata``.
A call whose response carried no usable token counts is charged its conservative estimate, so
the ledger can only over-count.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import ceil
from typing import Final

from video_analyzer.eval.cap_ocr_variants import THINKING_LOW, THINKING_MINIMAL, BenchmarkVariant
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.usage import estimate_call_cost_usd, lookup_model_pricing

DEFAULT_MAX_COST_USD: Final = 1.0
_IMAGE_TOKEN_TILE_PX: Final = 768
_IMAGE_TOKENS_PER_TILE: Final = 1120
"""Upper bound of the tokens one 768 px image tile can cost (the high media resolution)."""
_CHARS_PER_TOKEN: Final = 3
"""Pessimistic prompt-text ratio (English averages about four characters per token)."""
_ANSWER_TOKENS: Final = 1500
"""Allowance for the JSON answer: up to six tile readings, candidates and the reasoning text."""
_THINKING_ALLOWANCE_TOKENS: Final[dict[str | None, int]] = {
    None: 0,
    THINKING_MINIMAL: 1500,
    THINKING_LOW: 6000,
}
"""Extra billed output tokens per thinking level (thinking is billed at the output rate)."""


class UnpricedModelError(ValueError):
    """Raised when a Gemini variant uses a model without a configured price."""


def require_priced_models(
    variants: list[BenchmarkVariant], pricing: Mapping[str, Mapping[str, float]]
) -> None:
    """Refuse variants whose model is not priced, since their cost could not be guarded.

    Raises:
        UnpricedModelError: Naming every unpriced model and the setting that adds a price.
    """
    unpriced = sorted(
        {
            variant.model
            for variant in variants
            if variant.uses_gemini
            and variant.model is not None
            and lookup_model_pricing(variant.model, pricing) is None
        }
    )
    if unpriced:
        raise UnpricedModelError(
            f"no price configured for model(s) {', '.join(unpriced)}; the cost guard cannot run "
            "them. Add a price via GEMINI_MODEL_PRICING_USD_PER_1M."
        )


def estimate_input_tokens(image_height_px: int, image_width_px: int, prompt: str) -> int:
    """Conservative input tokens of one call: the sheet image plus the prompt text."""
    image_tiles = max(1, ceil(image_width_px / _IMAGE_TOKEN_TILE_PX)) * max(
        1, ceil(image_height_px / _IMAGE_TOKEN_TILE_PX)
    )
    return image_tiles * _IMAGE_TOKENS_PER_TILE + ceil(len(prompt) / _CHARS_PER_TOKEN)


def estimate_output_tokens(thinking_level: str | None) -> int:
    """Conservative billed output tokens: the JSON answer plus the thinking allowance."""
    return _ANSWER_TOKENS + _THINKING_ALLOWANCE_TOKENS[thinking_level]


@dataclass(slots=True)
class BudgetGuard:
    """Cumulative spend ledger and pre-call check for one benchmark run.

    Attributes:
        max_cost_usd: Ceiling for the whole run, across all variants.
        pricing: Per-1M-token USD prices (``Settings.resolved_gemini_model_pricing``).
        spent_usd: Real spend so far.
    """

    max_cost_usd: float
    pricing: Mapping[str, Mapping[str, float]]
    spent_usd: float = 0.0
    _max_observed: dict[str, float] = field(default_factory=dict)

    def estimate_next_call(
        self,
        variant: BenchmarkVariant,
        image_height_px: int,
        image_width_px: int,
        prompt: str,
    ) -> float:
        """Conservative cost of the variant's next call.

        The larger of a token-floor estimate for the model and the most expensive call this
        variant has actually made so far (which also covers the variant's mean).
        """
        if variant.model is None:
            return 0.0
        usage = GeminiTokenUsage(
            call_count=1,
            prompt_tokens=estimate_input_tokens(image_height_px, image_width_px, prompt),
            candidates_tokens=estimate_output_tokens(variant.thinking_level),
        )
        floor = estimate_call_cost_usd(variant.model, usage, self.pricing)
        return max(floor, self._max_observed.get(variant.name, 0.0))

    def would_exceed(self, next_call_estimate_usd: float) -> bool:
        """True when issuing a call of that estimated cost could pass ``max_cost_usd``."""
        return self.spent_usd + next_call_estimate_usd > self.max_cost_usd

    def charge(
        self,
        variant: BenchmarkVariant,
        usage: GeminiTokenUsage | None,
        fallback_estimate_usd: float,
    ) -> float:
        """Record a completed call and return its cost.

        ``fallback_estimate_usd`` is charged when the response had no usable token counts.
        """
        if variant.model is None:
            return 0.0
        cost = self._billed_cost(variant.model, usage, fallback_estimate_usd)
        self.spent_usd += cost
        self._max_observed[variant.name] = max(self._max_observed.get(variant.name, 0.0), cost)
        return cost

    def _billed_cost(
        self, model: str, usage: GeminiTokenUsage | None, fallback_estimate_usd: float
    ) -> float:
        if usage is None or usage.prompt_tokens is None or usage.candidates_tokens is None:
            return fallback_estimate_usd
        cost = estimate_call_cost_usd(model, usage, self.pricing)
        # A zero cost next to reported tokens means the counters were inconsistent (for example
        # unaccounted thinking tokens); never let such a call look free.
        if cost == 0.0 and (usage.total_tokens or 0) > 0:
            return fallback_estimate_usd
        return cost
