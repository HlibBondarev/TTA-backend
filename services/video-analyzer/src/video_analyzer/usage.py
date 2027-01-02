"""Gemini API token usage extraction, aggregation, and estimated USD cost calculation."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from video_analyzer.config import GEMINI_BATCH_PRICE_MULTIPLIER, normalize_gemini_model_name
from video_analyzer.schemas.draft import (
    GeminiCostEstimate,
    GeminiPricingTier,
    GeminiStageUsageDiagnostics,
    GeminiTokenUsage,
    GeminiUsageDiagnostics,
)

_TOKENS_PER_MILLION: float = 1_000_000.0
_USD_DECIMAL_PLACES: int = 6
_STANDARD_PRICE_MULTIPLIER: float = 1.0
_TIER_STANDARD: GeminiPricingTier = "standard"
_TIER_BATCH: GeminiPricingTier = "batch"
_TIER_MIXED: GeminiPricingTier = "mixed"


def _read_non_negative_int(source: Any, field_name: str) -> int | None:
    """Safely extract a non-negative integer counter from an object or mapping."""
    raw = (
        source.get(field_name) if isinstance(source, Mapping) else getattr(source, field_name, None)
    )
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return max(0, raw)
    return None


def extract_usage_metadata(response: Any) -> GeminiTokenUsage | None:
    """Extract normalized token counters from a google-genai response's usage_metadata.

    Missing counters are preserved as ``None`` rather than defaulted to ``0``.
    """
    metadata = (
        response.get("usage_metadata")
        if isinstance(response, Mapping)
        else getattr(response, "usage_metadata", None)
    )
    if metadata is None:
        return None

    prompt = _read_non_negative_int(metadata, "prompt_token_count")
    candidates = _read_non_negative_int(metadata, "candidates_token_count")
    thoughts = _read_non_negative_int(metadata, "thoughts_token_count")
    cached = _read_non_negative_int(metadata, "cached_content_token_count")
    total = _read_non_negative_int(metadata, "total_token_count")

    if all(value is None for value in (prompt, candidates, thoughts, cached, total)):
        return None

    return GeminiTokenUsage(
        call_count=1,
        prompt_tokens=prompt,
        candidates_tokens=candidates,
        thoughts_tokens=thoughts,
        cached_content_tokens=cached,
        total_tokens=total,
    )


def extract_usage_or_unknown(response: Any) -> GeminiTokenUsage:
    """Return the response's token usage, or a one-call entry with unknown counters.

    A completed Gemini call must always be counted. When the response carries no usable
    ``usage_metadata`` the entry keeps ``call_count=1`` while every token counter stays ``None``,
    so aggregated totals read as unknown (incomplete) instead of silently reporting ``0``.
    """
    usage = extract_usage_metadata(response)
    return usage if usage is not None else GeminiTokenUsage(call_count=1)


def _has_unaccounted_non_thought_tokens(item: GeminiTokenUsage) -> bool:
    """Return True when unaccounted tokens exist while thoughts_tokens is absent."""
    if item.has_unaccounted_tokens:
        return True
    if item.thoughts_tokens is not None:
        return False
    if item.prompt_tokens is None or item.candidates_tokens is None or item.total_tokens is None:
        return False
    return item.total_tokens > (item.prompt_tokens + item.candidates_tokens)


def _has_no_usage_metadata(item: GeminiTokenUsage) -> bool:
    """Return True for a counted call that carried no usable token counters at all."""
    return all(
        getattr(item, attr) is None
        for attr in (
            "prompt_tokens",
            "candidates_tokens",
            "thoughts_tokens",
            "cached_content_tokens",
            "total_tokens",
        )
    )


def _sum_strict_counter(items: list[GeminiTokenUsage], attr: str) -> int | None:
    """Sum a counter across active calls; return None if any active call omitted it."""
    values = [getattr(item, attr) for item in items]
    if any(value is None for value in values):
        return None
    return sum(values)


def _sum_optional_counter(items: list[GeminiTokenUsage], attr: str) -> int | None:
    """Sum an optional counter across active calls; return None if every call omitted it."""
    values = [getattr(item, attr) for item in items if getattr(item, attr) is not None]
    return sum(values) if values else None


def aggregate_token_usage(usages: Iterable[GeminiTokenUsage | None]) -> GeminiTokenUsage:
    """Sum token counters across multiple Gemini API calls, ignoring None and zero-call entries.

    A call without any usable metadata keeps every counter unknown in the aggregate, including the
    optional thoughts and cached counters, so totals are never understated. For the same reason
    the aggregate only counts as a batch when every call in it does.
    """
    active = [item for item in usages if item is not None and item.call_count > 0]
    if not active:
        return GeminiTokenUsage()

    has_unaccounted = any(_has_unaccounted_non_thought_tokens(item) for item in active)
    has_blind_call = any(_has_no_usage_metadata(item) for item in active)
    thoughts_tokens = (
        None
        if has_unaccounted or has_blind_call
        else _sum_optional_counter(active, "thoughts_tokens")
    )
    cached_tokens = (
        None if has_blind_call else _sum_optional_counter(active, "cached_content_tokens")
    )
    return GeminiTokenUsage(
        call_count=sum(item.call_count for item in active),
        prompt_tokens=_sum_strict_counter(active, "prompt_tokens"),
        candidates_tokens=_sum_strict_counter(active, "candidates_tokens"),
        thoughts_tokens=thoughts_tokens,
        cached_content_tokens=cached_tokens,
        total_tokens=_sum_strict_counter(active, "total_tokens"),
        has_unaccounted_tokens=has_unaccounted,
        is_batch=all(item.is_batch for item in active),
    )


def _lookup_model_pricing(
    model_name: str,
    pricing_table: Mapping[str, Mapping[str, float]],
) -> tuple[float, float] | None:
    """Resolve (input_usd_per_1m, output_usd_per_1m) for a model name after normalization."""
    normalized_target = normalize_gemini_model_name(model_name)
    if not normalized_target:
        return None

    direct = pricing_table.get(normalized_target)
    if direct is not None:
        return float(direct["input"]), float(direct["output"])

    for raw_key, rates in pricing_table.items():
        if normalize_gemini_model_name(str(raw_key)) == normalized_target:
            return float(rates["input"]), float(rates["output"])
    return None


def lookup_model_pricing(
    model_name: str,
    pricing_table: Mapping[str, Mapping[str, float]],
) -> tuple[float, float] | None:
    """Resolve (input_usd_per_1m, output_usd_per_1m) for a model, or ``None`` when unpriced."""
    return _lookup_model_pricing(model_name, pricing_table)


def _resolve_billable_tokens(usage: GeminiTokenUsage) -> tuple[int, int] | str:
    """Return (prompt_tokens, billable_output_tokens) or an explanatory error note."""
    if usage.prompt_tokens is None or usage.candidates_tokens is None:
        return (
            "Estimated cost unavailable due to incomplete token usage metadata "
            "(missing prompt or candidates token count)."
        )

    if usage.thoughts_tokens is None:
        if _has_unaccounted_non_thought_tokens(usage):
            return (
                "Estimated cost unavailable because total_token_count exceeds "
                "prompt + candidates tokens while thoughts_token_count is missing."
            )
        return usage.prompt_tokens, usage.candidates_tokens

    return usage.prompt_tokens, usage.candidates_tokens + usage.thoughts_tokens


def estimate_stage_cost(
    model_name: str,
    usage: GeminiTokenUsage,
    pricing_table: Mapping[str, Mapping[str, float]],
) -> GeminiCostEstimate:
    """Calculate estimated USD cost for a single stage's aggregated Gemini token usage.

    Calls of the Batch API (``usage.is_batch``) cost :data:`GEMINI_BATCH_PRICE_MULTIPLIER` times
    the configured rates. Thinking tokens (``thoughts_tokens``) are billed at the output token rate.
    When ``thoughts_tokens`` is absent and ``total_tokens`` is either absent or matches
    ``prompt_tokens + candidates_tokens``, absent thinking tokens are treated as 0 for billing.
    """
    tier = _TIER_BATCH if usage.is_batch else _TIER_STANDARD
    rates = _lookup_model_pricing(model_name, pricing_table)
    if rates is None:
        normalized = normalize_gemini_model_name(model_name) or model_name
        return _unavailable_cost_estimate(
            pricing_configured=False,
            note=f"No pricing configured for model '{normalized}'.",
            pricing_tier=tier,
        )

    billable = _resolve_billable_tokens(usage)
    if isinstance(billable, str):
        return _unavailable_cost_estimate(pricing_configured=True, note=billable, pricing_tier=tier)

    prompt_tokens, billable_output_tokens = billable
    input_rate, output_rate = rates
    multiplier = GEMINI_BATCH_PRICE_MULTIPLIER if usage.is_batch else _STANDARD_PRICE_MULTIPLIER
    input_cost = (prompt_tokens / _TOKENS_PER_MILLION) * input_rate * multiplier
    output_cost = (billable_output_tokens / _TOKENS_PER_MILLION) * output_rate * multiplier
    total_cost = input_cost + output_cost

    return GeminiCostEstimate(
        currency="USD",
        is_estimate=True,
        pricing_configured=True,
        input_cost_usd=round(input_cost, _USD_DECIMAL_PLACES),
        output_cost_usd=round(output_cost, _USD_DECIMAL_PLACES),
        total_cost_usd=round(total_cost, _USD_DECIMAL_PLACES),
        pricing_tier=tier,
    )


def estimate_call_cost_usd(
    model_name: str,
    usage: GeminiTokenUsage,
    pricing_table: Mapping[str, Mapping[str, float]],
) -> float:
    """Estimate the USD cost of one call for budget enforcement.

    The figure is intentionally a conservative upper bound: every prompt token is billed at the
    input rate of its tier (batch or standard) and cached-content discounts are ignored, so the
    budget breaker never under-counts spend and its behavior stays predictable.

    Returns ``0.0`` when pricing or token metadata is unavailable, so an unpriced model never
    trips the cost breaker (the call-count limit still applies).
    """
    estimate = estimate_stage_cost(model_name, usage, pricing_table)
    return estimate.total_cost_usd or 0.0


def _stage_model_label(stage: GeminiStageUsageDiagnostics) -> str:
    """Return a normalized model label for a stage, falling back to the raw name or 'unknown'."""
    return normalize_gemini_model_name(stage.model or "") or (stage.model or "unknown")


def _unavailable_cost_estimate(
    *, pricing_configured: bool, note: str, pricing_tier: GeminiPricingTier | None
) -> GeminiCostEstimate:
    """Build a cost estimate carrying no amounts, only an explanatory note."""
    return GeminiCostEstimate(
        currency="USD",
        is_estimate=True,
        pricing_configured=pricing_configured,
        input_cost_usd=None,
        output_cost_usd=None,
        total_cost_usd=None,
        pricing_tier=pricing_tier,
        note=note,
    )


def _combined_tier(stages: Iterable[GeminiStageUsageDiagnostics]) -> GeminiPricingTier | None:
    """Return the tier that all stages share, or ``mixed``.

    A stage of an older draft has no tier. It was interactive, because nothing else existed.
    """
    tiers = {stage.estimated_cost.pricing_tier for stage in stages if stage.estimated_cost}
    if not tiers - {None}:
        return None
    named = {tier or _TIER_STANDARD for tier in tiers}
    return named.pop() if len(named) == 1 else _TIER_MIXED


def _combine_stage_costs(
    stages: Iterable[GeminiStageUsageDiagnostics],
) -> GeminiCostEstimate | None:
    """Combine per-stage cost estimates across stages that recorded Gemini usage.

    Every estimate already has the multiplier of its own tier, so the amounts are only added.
    """
    active_stages = [stage for stage in stages if stage.usage.call_count > 0]
    if not active_stages:
        return None

    tier = _combined_tier(active_stages)
    unconfigured_models: list[str] = []
    has_incomplete_metadata = False
    input_total = 0.0
    output_total = 0.0
    combined_total = 0.0

    for stage in active_stages:
        estimate = stage.estimated_cost
        if estimate is None or not estimate.pricing_configured:
            model_label = _stage_model_label(stage)
            if model_label not in unconfigured_models:
                unconfigured_models.append(model_label)
        elif estimate.total_cost_usd is None:
            has_incomplete_metadata = True
        else:
            input_total += estimate.input_cost_usd or 0.0
            output_total += estimate.output_cost_usd or 0.0
            combined_total += estimate.total_cost_usd

    if unconfigured_models:
        models_str = ", ".join(unconfigured_models)
        return _unavailable_cost_estimate(
            pricing_configured=False,
            note=(
                "Total estimated cost unavailable; "
                f"unconfigured pricing for model(s): {models_str}."
            ),
            pricing_tier=tier,
        )

    if has_incomplete_metadata:
        return _unavailable_cost_estimate(
            pricing_configured=True,
            note=(
                "Total estimated cost unavailable due to incomplete token usage metadata "
                "in one or more active stages."
            ),
            pricing_tier=tier,
        )

    return GeminiCostEstimate(
        currency="USD",
        is_estimate=True,
        pricing_configured=True,
        input_cost_usd=round(input_total, _USD_DECIMAL_PLACES),
        output_cost_usd=round(output_total, _USD_DECIMAL_PLACES),
        total_cost_usd=round(combined_total, _USD_DECIMAL_PLACES),
        pricing_tier=tier,
    )


def build_gemini_usage_diagnostics(
    *,
    pass1_model: str,
    pass1_usages: Iterable[GeminiTokenUsage | None],
    pass2_model: str,
    pass2_usages: Iterable[GeminiTokenUsage | None],
    pricing_table: Mapping[str, Mapping[str, float]],
    verifier_model: str | None = None,
    verifier_usages: Iterable[GeminiTokenUsage | None] = (),
) -> GeminiUsageDiagnostics:
    """Aggregate per-slot Gemini token usage (Pass 1, verifier, Pass 2) and estimated USD cost.

    Usages tagged with a ``model_name`` are priced at that model's rates; the others at the rates
    of their slot's model.
    """
    pass1_parts = usage_by_model(pass1_model, pass1_usages, pricing_table)
    verifier_parts = usage_by_model(verifier_model, verifier_usages, pricing_table)
    pass2_parts = usage_by_model(pass2_model, pass2_usages, pricing_table)
    pass1_stage = _merge_model_stages(pass1_model, pass1_parts)
    verifier_stage = _merge_model_stages(verifier_model, verifier_parts)
    pass2_stage = _merge_model_stages(pass2_model, pass2_parts)

    return GeminiUsageDiagnostics(
        pass1=pass1_stage,
        verifier=verifier_stage,
        pass2=pass2_stage,
        total=aggregate_token_usage(
            stage.usage for stage in (pass1_stage, verifier_stage, pass2_stage)
        ),
        # Combined per model, so a missing price is reported for the model that lacks it.
        estimated_cost=_combine_stage_costs([*pass1_parts, *verifier_parts, *pass2_parts]),
    )


def with_pass2_runs(
    usage: GeminiUsageDiagnostics,
    pass2_model: str,
    runs: Sequence[GeminiStageUsageDiagnostics],
) -> GeminiUsageDiagnostics:
    """Return a copy in which Pass 2 is the sum of several runs.

    Args:
        usage: Usage of the other slots, which stays as it is.
        pass2_model: Model that the slot has now.
        runs: Runs of Pass 2 as returned by :func:`usage_by_model`. Each one keeps the cost that
            it had, whatever the models and the prices are now.
    """
    pass2 = _merge_model_stages(pass2_model, runs)
    other_slots = (usage.pass1, usage.verifier)
    return usage.model_copy(
        update={
            "pass2": pass2,
            "total": aggregate_token_usage(slot.usage for slot in (*other_slots, pass2)),
            "estimated_cost": _combine_stage_costs([*other_slots, *runs]),
        }
    )


def usage_by_model(
    model_name: str | None,
    usages: Iterable[GeminiTokenUsage | None],
    pricing_table: Mapping[str, Mapping[str, float]],
) -> list[GeminiStageUsageDiagnostics]:
    """One diagnostics entry per model and pricing tier that served the stage, in first-use order.

    An untagged usage belongs to the stage's ``model_name``. Batch and interactive calls of one
    model have different prices and are never in one entry. Empty when the stage made no call.
    """
    groups: dict[tuple[str, bool], tuple[str | None, list[GeminiTokenUsage]]] = {}
    for item in usages:
        if item is None or item.call_count <= 0:
            continue
        effective = item.model_name or model_name
        key = (normalize_gemini_model_name(effective or ""), item.is_batch)
        groups.setdefault(key, (effective, []))[1].append(item)
    return [
        _build_stage_diagnostics(effective, items, pricing_table)
        for effective, items in groups.values()
    ]


def _merge_model_stages(
    model_name: str | None, parts: Sequence[GeminiStageUsageDiagnostics]
) -> GeminiStageUsageDiagnostics:
    """Merge the per-model entries of one stage; costs are summed at each model's own rates."""
    cost = parts[0].estimated_cost if len(parts) == 1 else _combine_stage_costs(parts)
    return GeminiStageUsageDiagnostics(
        model=model_name,
        usage=aggregate_token_usage(part.usage for part in parts),
        estimated_cost=cost,
    )


def _build_stage_diagnostics(
    model_name: str | None,
    usages: Iterable[GeminiTokenUsage | None],
    pricing_table: Mapping[str, Mapping[str, float]],
) -> GeminiStageUsageDiagnostics:
    """Aggregate and price usages that were all served by ``model_name``."""
    usage = aggregate_token_usage(usages)
    cost = (
        estimate_stage_cost(model_name, usage, pricing_table)
        if model_name is not None and usage.call_count > 0
        else None
    )
    return GeminiStageUsageDiagnostics(model=model_name, usage=usage, estimated_cost=cost)
