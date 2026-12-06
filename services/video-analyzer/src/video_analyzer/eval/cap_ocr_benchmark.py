"""Offline cap-OCR benchmark over saved crop sheets (#209).

Replays the cap OCR on the ``event_NNN_crops.jpg`` sheets a Pass 2 run saved, for every named
variant (model, prompt strictness, crop filter, thinking level), and scores each reading against
the hand-labelled cap that is *visible* on the sheet. No video, detector or Roboflow call is
needed. Gemini variants are paid, so every call goes through the strict pre-call budget guard
(:mod:`video_analyzer.eval.cap_ocr_budget`); the ``recorded`` variant only re-scores the
persisted ``ocr`` block and costs nothing.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import numpy as np

from video_analyzer.eval.cap_ocr_budget import (
    DEFAULT_MAX_COST_USD,
    BudgetGuard,
    require_priced_models,
)
from video_analyzer.eval.cap_ocr_filter import apply_crop_filter, decode_sheet
from video_analyzer.eval.cap_ocr_labels import (
    CropLabel,
    event_index_of,
    list_unlabelled,
)
from video_analyzer.eval.cap_ocr_metrics import (
    OUTCOME_ERROR,
    SheetRow,
    classify_outcome,
    compute_metrics,
    format_rate,
)
from video_analyzer.eval.cap_ocr_variants import (
    PROMPT_BUILDERS,
    BenchmarkVariant,
)
from video_analyzer.gemini.resilience import (
    BreakerReason,
    GeminiCallBlockedError,
    GeminiJobScope,
    GeminiResilience,
    job_scope,
)
from video_analyzer.pass2.cap_resolver import (
    CapResolutionError,
    CapResolutionResult,
    GeminiCropGridCapResolver,
)
from video_analyzer.pass2.crop_selector import SelectedCrops
from video_analyzer.pass2.debug_artifacts import event_json_path
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.sport.profile import SportProfile, WaterPoloProfile
from video_analyzer.usage import aggregate_token_usage

logger = logging.getLogger(__name__)

REPORT_SCHEMA_VERSION: Final = 1
_SLOT_PREFIX: Final = "cap_ocr_benchmark"


class BenchmarkConfigError(ValueError):
    """Raised when the benchmark inputs cannot support the requested variants."""


@dataclass(frozen=True, slots=True)
class GeminiAccess:
    """How Gemini variants reach the API (``client`` lets tests inject a fake)."""

    api_key: str = ""
    client: Any = None
    timeout_sec: float = 180.0
    rpm: int | None = None
    max_retries: int = 3
    retry_base_sec: float = 2.0
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True, slots=True)
class BenchmarkInputs:
    """Everything the benchmark reads: sheets, labels and the per-sheet prompt context.

    ``tracked_cap_color`` and ``opponent_cap_color`` override the colors recorded in each
    ``event_NNN_pass2.json`` ``ocr`` block (they also fill in runs made with ``--skip-ocr``).
    """

    debug_dir: Path
    labels: Mapping[str, CropLabel]
    allowed_cap_numbers: tuple[int, ...] | None = None
    tracked_cap_color: str | None = None
    opponent_cap_color: str | None = None
    profile: SportProfile = field(default_factory=WaterPoloProfile)


@dataclass(frozen=True, slots=True)
class _SheetTask:
    """One labelled sheet with its Pass 2 record and prompt colors."""

    name: str
    event_index: int
    label: CropLabel
    record: dict[str, Any] | None
    expected_cap_color: str | None
    opponent_cap_color: str | None

    def row(self, **fields: Any) -> SheetRow:
        """A result row of this sheet."""
        return SheetRow(
            sheet=self.name,
            event_index=self.event_index,
            visible_cap=self.label.visible_cap,
            label_cap_color=self.label.cap_color,
            **fields,
        )

    def error_row(self, message: str, cost_usd: float = 0.0) -> SheetRow:
        """An error row that scores nothing."""
        return self.row(outcome=OUTCOME_ERROR, error=message, cost_usd=cost_usd)


@dataclass(frozen=True, slots=True)
class _PreparedSheet:
    """The image to send, or ``None`` bytes when the crop filter dropped every tile."""

    jpeg: bytes | None
    bgr: np.ndarray | None


@dataclass(slots=True)
class VariantReport:
    """Rows, metrics and usage of one variant."""

    variant: BenchmarkVariant
    rows: list[SheetRow]
    usages: list[GeminiTokenUsage]
    cost_usd: float
    stopped_by_budget: bool = False
    not_evaluated: int = 0
    aborted: str | None = None
    dispatched_calls: int = 0
    """Requests actually sent (retries included); blocked or refused calls are not counted."""
    metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.metrics = compute_metrics(self.rows)

    def usage_dict(self) -> dict[str, Any]:
        """Dispatched calls, token usage of the responses, cost and the budget flag."""
        usage = aggregate_token_usage(self.usages)
        return {
            "calls": self.dispatched_calls,
            "promptTokens": usage.prompt_tokens,
            "candidatesTokens": usage.candidates_tokens,
            "thoughtsTokens": usage.thoughts_tokens,
            "totalTokens": usage.total_tokens,
            "estimatedCostUsd": round(self.cost_usd, 6),
            "stoppedByBudget": self.stopped_by_budget,
        }

    def to_dict(self) -> dict[str, Any]:
        """JSON form of the variant's section of the report."""
        return {
            **self.variant.to_dict(),
            **self.metrics,
            "usage": self.usage_dict(),
            "notEvaluatedSheets": self.not_evaluated,
            "aborted": self.aborted,
            "rows": [row.to_dict() for row in self.rows],
        }


@dataclass(slots=True)
class BenchmarkReport:
    """The full benchmark result."""

    variants: list[VariantReport]
    max_cost_usd: float
    total_spent_usd: float
    labelled_sheets: int
    unlabelled_sheets: list[str]

    @property
    def stopped_by_budget(self) -> bool:
        """True when any variant stopped because of ``--max-cost``."""
        return any(report.stopped_by_budget for report in self.variants)

    def to_dict(self) -> dict[str, Any]:
        """JSON form of the whole report."""
        return {
            "schemaVersion": REPORT_SCHEMA_VERSION,
            "maxCostUsd": self.max_cost_usd,
            "totalSpentUsd": round(self.total_spent_usd, 6),
            "stoppedByBudget": self.stopped_by_budget,
            "labelledSheets": self.labelled_sheets,
            "unlabelledSkipped": len(self.unlabelled_sheets),
            "unlabelledSheets": self.unlabelled_sheets,
            "variants": [report.to_dict() for report in self.variants],
        }

    def format_table(self) -> list[str]:
        """A concise human-readable comparison of the variants."""
        header = (
            f"{'variant':<30} {'scored':>6} {'read.acc':>8} {'unread.abst':>11} "
            f"{'conf.wrong':>10} {'wrong/conf':>10} {'color':>7} {'calls':>5} {'cost$':>8}  note"
        )
        lines = [header, "-" * len(header)]
        lines += [_table_line(report) for report in self.variants]
        lines.append(
            f"total spent ${self.total_spent_usd:.4f} of ${self.max_cost_usd:.2f} budget; "
            f"{self.labelled_sheets} labelled sheet(s), "
            f"{len(self.unlabelled_sheets)} unlabelled skipped."
        )
        return lines


def _table_line(report: VariantReport) -> str:
    metrics = report.metrics
    notes = []
    if report.stopped_by_budget:
        notes.append(f"STOPPED BY BUDGET ({report.not_evaluated} sheet(s) not evaluated)")
    if report.aborted:
        notes.append(f"aborted: {report.aborted}")
    if metrics["errorCount"]:
        notes.append(f"{metrics['errorCount']} error(s)")
    wrong_rate = f"{metrics['confidentWrongCount']} ({format_rate(metrics['confidentWrongRate'])})"
    return (
        f"{report.variant.name:<30} {metrics['scoredSheets']:>6} "
        f"{format_rate(metrics['readableAccuracy']):>8} "
        f"{format_rate(metrics['unreadableAbstentionRate']):>11} {wrong_rate:>10} "
        f"{format_rate(metrics['confidentWrongAmongConfidentRate']):>10} "
        f"{format_rate(metrics['capColorAccuracy']):>7} "
        f"{report.usage_dict()['calls']:>5} {report.cost_usd:>8.4f}  {'; '.join(notes)}"
    )


def write_report(report: BenchmarkReport, path: Path) -> None:
    """Write the structured JSON report, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report.to_dict(), indent=2, allow_nan=False)
    # The destination is the operator's own --json-out, as for every other CLI report.
    path.write_text(text, encoding="utf-8")  # NOSONAR


def _load_record(debug_dir: Path, event_index: int) -> dict[str, Any] | None:
    path = event_json_path(debug_dir, event_index)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _recorded_color(record: dict[str, Any] | None, key: str) -> str | None:
    ocr = (record or {}).get("ocr")
    value = ocr.get(key) if isinstance(ocr, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _build_task(inputs: BenchmarkInputs, name: str) -> _SheetTask:
    index = event_index_of(name)
    record = _load_record(inputs.debug_dir, index)
    return _SheetTask(
        name=name,
        event_index=index,
        label=inputs.labels[name],
        record=record,
        expected_cap_color=inputs.tracked_cap_color or _recorded_color(record, "expectedCapColor"),
        opponent_cap_color=inputs.opponent_cap_color or _recorded_color(record, "opponentCapColor"),
    )


def _recorded_row(task: _SheetTask) -> SheetRow:
    """Score the persisted ``ocr`` block of a sheet's Pass 2 record (no API call)."""
    ocr = (task.record or {}).get("ocr")
    if not isinstance(ocr, dict):
        return task.error_row(f"event_{task.event_index:03d}_pass2.json has no recorded ocr block.")
    predicted = ocr.get("resolvedCapNumber")
    if isinstance(predicted, bool) or not (predicted is None or isinstance(predicted, int)):
        return task.error_row(f"recorded resolvedCapNumber is invalid: {predicted!r}.")
    confidence = ocr.get("confidence")
    return task.row(
        predicted_cap=predicted,
        confidence=float(confidence) if isinstance(confidence, (int, float)) else 0.0,
        observed_cap_color=_recorded_color(task.record, "observedCapColor"),
        outcome=classify_outcome(task.label.visible_cap, predicted),
    )


class _VariantSession:
    """Runs one Gemini variant sheet by sheet under the budget guard."""

    def __init__(
        self,
        variant: BenchmarkVariant,
        inputs: BenchmarkInputs,
        guard: BudgetGuard,
        access: GeminiAccess,
    ) -> None:
        self.variant = variant
        self.rows: list[SheetRow] = []
        self.usages: list[GeminiTokenUsage] = []
        self.cost_usd = 0.0
        self.stopped_by_budget = False
        self.aborted: str | None = None
        self._inputs = inputs
        self._guard = guard
        self._resolver = self._build_resolver(access)

    def _build_resolver(self, access: GeminiAccess) -> GeminiCropGridCapResolver:
        model = self.variant.model or ""
        resilience = GeminiResilience(
            f"{_SLOT_PREFIX}:{self.variant.name}",
            model,
            rpm=access.rpm,
            max_retries=access.max_retries,
            retry_base_sec=access.retry_base_sec,
            pricing_table=self._guard.pricing,
            sleep=access.sleep,
        )
        return GeminiCropGridCapResolver(
            api_key=access.api_key,
            model_name=model,
            timeout_sec=access.timeout_sec,
            client=access.client,
            thinking_level=self.variant.thinking_level,
            resilience=resilience,
            prompt_builder=PROMPT_BUILDERS[self.variant.prompt_mode],
        )

    def evaluate(self, task: _SheetTask) -> bool:
        """Evaluate one sheet; ``False`` tells the caller to stop this variant."""
        try:
            prepared = self._prepare(task)
        except (OSError, ValueError) as exc:
            self.rows.append(task.error_row(f"cannot load the crop sheet: {exc}"))
            return True
        if prepared.jpeg is None or prepared.bgr is None:
            self.rows.append(self._filtered_out_row(task))
            return True
        estimate = self._estimate(task, prepared.bgr)
        if self._guard.would_exceed(estimate):
            self._stop_for_budget(estimate)
            return False
        return self._call(task, prepared, estimate)

    def _prepare(self, task: _SheetTask) -> _PreparedSheet:
        data = (self._inputs.debug_dir / task.name).read_bytes()
        sheet = decode_sheet(data)
        crop_filter = self.variant.crop_filter
        if crop_filter is None:
            return _PreparedSheet(data, sheet)
        geometry = self._inputs.profile.cap_zone_geometry
        outcome = apply_crop_filter(sheet, crop_filter, task.record, geometry)
        return _PreparedSheet(outcome.sheet_jpeg, outcome.sheet_bgr)

    @staticmethod
    def _filtered_out_row(task: _SheetTask) -> SheetRow:
        outcome = classify_outcome(task.label.visible_cap, None)
        return task.row(outcome=outcome, skipped_by_filter=True)

    def _prompt_kwargs(self, task: _SheetTask) -> dict[str, Any]:
        profile = self._inputs.profile
        return {
            "allowed_cap_numbers": list(self._inputs.allowed_cap_numbers or ()),
            "expected_cap_color": task.expected_cap_color,
            "opponent_cap_color": task.opponent_cap_color,
            "crop_subject": profile.pass2_crop_subject,
            "occlusion_hint": profile.pass2_occlusion_hint,
            "goalkeeper_cap_color": profile.goalkeeper_cap_color,
        }

    def _estimate(self, task: _SheetTask, sheet: np.ndarray) -> float:
        prompt = PROMPT_BUILDERS[self.variant.prompt_mode](**self._prompt_kwargs(task))
        height, width = sheet.shape[:2]
        return self._guard.estimate_next_call(self.variant, height, width, prompt)

    def _stop_for_budget(self, estimate: float) -> None:
        self.stopped_by_budget = True
        logger.warning(
            "Cap OCR benchmark variant %s stopped before its next call: spent $%.4f plus "
            "estimated $%.4f would pass the $%.2f --max-cost budget.",
            self.variant.name,
            self._guard.spent_usd,
            estimate,
            self._guard.max_cost_usd,
        )

    def _call(self, task: _SheetTask, prepared: _PreparedSheet, estimate: float) -> bool:
        crops = SelectedCrops(
            crops=[],
            contact_sheet_jpeg=prepared.jpeg or b"",
            contact_sheet_bgr=prepared.bgr if prepared.bgr is not None else np.empty((0, 0, 3)),
        )
        profile = self._inputs.profile
        try:
            result = self._resolver.resolve(
                selected_crops=crops,
                allowed_cap_numbers=list(self._inputs.allowed_cap_numbers or ()),
                cap_color_hint=task.expected_cap_color,
                crop_subject=profile.pass2_crop_subject,
                occlusion_hint=profile.pass2_occlusion_hint,
                opponent_cap_color=task.opponent_cap_color,
                goalkeeper_cap_color=profile.goalkeeper_cap_color,
            )
        except GeminiCallBlockedError as exc:
            self._handle_blocked(task, exc, estimate)
            return False
        except CapResolutionError as exc:
            self._record_failure(task, exc, self._charge(exc.token_usage, estimate))
            return True
        except (RuntimeError, ValueError, OSError) as exc:
            self._record_failure(task, exc, 0.0)
            return True
        cost = self._charge(result.token_usage, estimate)
        self.rows.append(self._result_row(task, result, cost))
        return True

    def _charge(self, usage: GeminiTokenUsage | None, estimate: float) -> float:
        cost = self._guard.charge(self.variant, usage, estimate)
        self.cost_usd += cost
        self.usages.append(usage if usage is not None else GeminiTokenUsage(call_count=1))
        return cost

    def _record_failure(self, task: _SheetTask, exc: Exception, cost: float) -> None:
        logger.warning("Cap OCR benchmark %s failed on %s: %s", self.variant.name, task.name, exc)
        self.rows.append(task.error_row(str(exc), cost))

    def _handle_blocked(
        self, task: _SheetTask, exc: GeminiCallBlockedError, estimate: float
    ) -> None:
        if exc.reason is BreakerReason.BUDGET_EXCEEDED:
            self._stop_for_budget(estimate)
            return
        self.aborted = str(exc)
        logger.error("Cap OCR benchmark variant %s aborted: %s", self.variant.name, exc)
        self.rows.append(task.error_row(str(exc)))

    @staticmethod
    def _result_row(task: _SheetTask, result: CapResolutionResult, cost: float) -> SheetRow:
        return task.row(
            predicted_cap=result.resolved_cap_number,
            confidence=result.confidence,
            observed_cap_color=result.observed_cap_color,
            outcome=classify_outcome(task.label.visible_cap, result.resolved_cap_number),
            cost_usd=cost,
        )


class CapOcrBenchmark:
    """Runs named variants over the labelled crop sheets of a debug directory."""

    def __init__(
        self,
        inputs: BenchmarkInputs,
        pricing: Mapping[str, Mapping[str, float]],
        max_cost_usd: float = DEFAULT_MAX_COST_USD,
        access: GeminiAccess | None = None,
    ) -> None:
        if max_cost_usd < 0.0:
            raise BenchmarkConfigError("--max-cost must be non-negative.")
        self._inputs = inputs
        self._pricing = pricing
        self._max_cost_usd = max_cost_usd
        self._access = access or GeminiAccess()
        names = sorted(
            (name for name, label in inputs.labels.items() if label.is_labelled),
            key=event_index_of,
        )
        self._tasks = [_build_task(inputs, name) for name in names]

    def run(self, variants: list[BenchmarkVariant]) -> BenchmarkReport:
        """Run every variant; budget stops and per-sheet failures never lose partial results.

        Raises:
            BenchmarkConfigError: When a Gemini variant lacks the roster or a price. Raised
                before any call is made.
        """
        self._validate(variants)
        guard = BudgetGuard(self._max_cost_usd, self._pricing)
        scope = GeminiJobScope(max_cost_usd=self._max_cost_usd)
        with job_scope(scope):
            reports = [self._run_variant(variant, guard, scope) for variant in variants]
        return BenchmarkReport(
            variants=reports,
            max_cost_usd=self._max_cost_usd,
            total_spent_usd=guard.spent_usd,
            labelled_sheets=len(self._tasks),
            unlabelled_sheets=self._unlabelled(),
        )

    def _unlabelled(self) -> list[str]:
        return list_unlabelled(self._inputs.debug_dir, dict(self._inputs.labels))

    def _validate(self, variants: list[BenchmarkVariant]) -> None:
        gemini = [variant for variant in variants if variant.uses_gemini]
        if not gemini:
            return
        if not self._inputs.allowed_cap_numbers:
            raise BenchmarkConfigError(
                "Gemini variants need the roster cap numbers: pass --snapshot with a lineup."
            )
        if not self._access.api_key.strip() and self._access.client is None:
            raise BenchmarkConfigError("GEMINI_API_KEY must be set to run Gemini variants.")
        self._require_labels_in_roster(self._inputs.allowed_cap_numbers)
        try:
            require_priced_models(gemini, self._pricing)
        except ValueError as exc:
            raise BenchmarkConfigError(str(exc)) from exc

    def _require_labels_in_roster(self, roster: tuple[int, ...]) -> None:
        """The resolver only accepts roster caps, so a label outside it could never be matched.

        Label a sheet that shows a non-roster cap (for example the opponent's) as ``unreadable``:
        abstaining is the correct production behavior there.
        """
        outside = [
            f"{task.name} (#{task.label.visible_cap})"
            for task in self._tasks
            if isinstance(task.label.visible_cap, int) and task.label.visible_cap not in roster
        ]
        if outside:
            raise BenchmarkConfigError(
                "visibleCap outside the roster cannot be read by the roster-constrained OCR; "
                f"label these sheets 'unreadable' instead: {', '.join(outside)}."
            )

    def _run_variant(
        self, variant: BenchmarkVariant, guard: BudgetGuard, scope: GeminiJobScope
    ) -> VariantReport:
        if not variant.uses_gemini:
            rows = [_recorded_row(task) for task in self._tasks]
            return VariantReport(variant=variant, rows=rows, usages=[], cost_usd=0.0)
        session = _VariantSession(variant, self._inputs, guard, self._access)
        # The job budget counts every dispatched attempt, retries included.
        calls_before = scope.budget.calls
        for task in self._tasks:
            if not session.evaluate(task):
                break
        report = VariantReport(
            variant=variant,
            rows=session.rows,
            usages=session.usages,
            cost_usd=session.cost_usd,
            stopped_by_budget=session.stopped_by_budget,
            not_evaluated=len(self._tasks) - len(session.rows),
            aborted=session.aborted,
            dispatched_calls=scope.budget.calls - calls_before,
        )
        self._log_variant(report, guard)
        return report

    def _log_variant(self, report: VariantReport, guard: BudgetGuard) -> None:
        logger.info(
            "Cap OCR benchmark variant %s: %d call(s), cost $%.4f, total $%.4f of $%.2f%s.",
            report.variant.name,
            report.usage_dict()["calls"],
            report.cost_usd,
            guard.spent_usd,
            self._max_cost_usd,
            " (STOPPED BY BUDGET)" if report.stopped_by_budget else "",
        )
