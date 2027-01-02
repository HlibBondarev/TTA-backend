"""Shared Gemini resilience layer: pacing, classified retries, and circuit/budget breakers.

One :class:`GeminiResilience` instance guards one model slot (Pass 1, verifier, fast verifier,
Pass 2 or the protocol scanner):

* a per-model RPM pacer spaces calls so the quota is not exceeded,
* transient failures (500/502/503/504, timeouts) and short per-minute 429s are retried with
  jittered exponential backoff, honoring the server's ``retryDelay``,
* non-retryable failures (400/401/403, daily ``PerDay`` 429, ``retryDelay`` > 60 s) are never
  retried and open a circuit breaker so the rest of the job stops calling Gemini,
* a per-job budget breaker enforces ``GEMINI_MAX_CALLS_PER_JOB`` and
  ``GEMINI_MAX_ESTIMATED_COST_USD``.

Breaker and budget state is job-scoped (see :class:`GeminiJobScope`) because one orchestrator
serves several concurrent jobs, whereas the RPM pacer is process-wide because quotas are too.
"""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

from video_analyzer.config import Settings, parse_gemini_model_pricing
from video_analyzer.logging_utils import redact_secrets
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.usage import estimate_call_cost_usd, extract_usage_metadata

logger = logging.getLogger(__name__)

SHORT_RETRY_DELAY_LIMIT_SEC: float = 60.0
MAX_BACKOFF_SEC: float = 60.0
# Operation labels used in retry / exhaustion logs to tell API surfaces apart.
GENERATE_CONTENT_LABEL: str = "generate_content"
FILES_UPLOAD_LABEL: str = "files.upload"
# The two verifier tiers: separate slots, so a breaker opened by one model never stops the other.
VERIFIER_SLOT: str = "verifier"
VERIFIER_FAST_SLOT: str = "verifier_fast"
# Match Studio paper protocol scanner (one image per request).
PROTOCOL_SLOT: str = "protocol"
_NOT_AVAILABLE: str = "none"
_MAX_DETAIL_CHARS: int = 300
_TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({408, 500, 502, 503, 504})
_HTTP_TOO_MANY_REQUESTS: int = 429
_DAILY_QUOTA_MARKER: str = "perday"
_RETRY_DELAY_TEXT_PATTERN = re.compile(
    r"retry(?:Delay)?\W{0,6}(?:in\W{0,3})?(\d+(?:\.\d+)?)\s*(ms|s)\b", re.IGNORECASE
)
# Linear-time: input is stripped first and only one optional whitespace run precedes the unit.
_DELAY_STRING_PATTERN = re.compile(r"(\d+(?:\.\d+)?)(?:\s*(ms|s))?")


class BreakerReason(StrEnum):
    """Why a circuit breaker opened."""

    QUOTA_EXHAUSTED = "quota_exhausted"
    API_ERROR = "api_error"
    BUDGET_EXCEEDED = "budget_exceeded"


class GeminiErrorKind(StrEnum):
    """Retry class assigned to a Gemini failure."""

    TRANSIENT = "transient"
    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    PERMANENT = "permanent"
    UNKNOWN = "unknown"


class GeminiResilienceError(RuntimeError):
    """Base class for failures raised by the resilience layer."""


class GeminiCallBlockedError(GeminiResilienceError):
    """Raised when a call is refused or fails non-retryably and a breaker is (now) open."""

    def __init__(self, slot: str, reason: BreakerReason, detail: str = "") -> None:
        self.slot = slot
        self.reason = reason
        self.detail = detail
        suffix = f": {detail}" if detail else ""
        super().__init__(f"Gemini {slot} calls blocked ({reason.value}){suffix}")


class GeminiRetriesExhaustedError(GeminiResilienceError):
    """Raised when a retriable Gemini failure persisted through every allowed retry."""


@dataclass(frozen=True, slots=True)
class ErrorClassification:
    """Retry decision derived from one Gemini exception."""

    kind: GeminiErrorKind
    retry_after_sec: float | None = None
    status_code: int | None = None


@dataclass(frozen=True, slots=True)
class FailureDiagnostics:
    """Structured, log-friendly description of one failed Gemini attempt."""

    kind: GeminiErrorKind
    status_code: int | None
    retry_after_sec: float | None
    detail: str

    @classmethod
    def describe(
        cls,
        exc: BaseException,
        classification: ErrorClassification,
        redacted_secrets: Collection[str] = (),
    ) -> FailureDiagnostics:
        """Build diagnostics from ``exc`` and its classification.

        The detail is whitespace-folded, and secrets are removed before it is shortened: a cut
        through the middle of a secret would leave a part that no longer matches.
        """
        text = redact_secrets(f"{type(exc).__name__}: {exc}", redacted_secrets)
        detail = " ".join(text.split())
        return cls(
            kind=classification.kind,
            status_code=classification.status_code,
            retry_after_sec=classification.retry_after_sec,
            detail=detail[:_MAX_DETAIL_CHARS],
        )

    @property
    def status_text(self) -> str:
        """HTTP status code, or ``none`` when the failure carried no status."""
        return _NOT_AVAILABLE if self.status_code is None else str(self.status_code)

    @property
    def retry_delay_text(self) -> str:
        """Server-suggested ``retryDelay`` (e.g. ``12.0s``), or ``none`` when absent."""
        return _NOT_AVAILABLE if self.retry_after_sec is None else f"{self.retry_after_sec:.1f}s"


def _status_code_of(exc: BaseException) -> int | None:
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    response_status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(response_status, int) and not isinstance(response_status, bool):
        return response_status
    return None


def _error_text(exc: BaseException) -> str:
    parts = [str(exc), str(getattr(exc, "status", "") or "")]
    details = getattr(exc, "details", None)
    if details is not None:
        try:
            parts.append(json.dumps(details, default=str))
        except (TypeError, ValueError):
            parts.append(str(details))
    return " ".join(parts)


def _find_key(payload: Any, key: str) -> Any:
    if isinstance(payload, Mapping):
        if key in payload:
            return payload[key]
        return next((hit for v in payload.values() if (hit := _find_key(v, key)) is not None), None)
    if isinstance(payload, list):
        return next((hit for v in payload if (hit := _find_key(v, key)) is not None), None)
    return None


def _parse_delay_value(raw: Any) -> float | None:
    if isinstance(raw, Mapping):
        seconds = raw.get("seconds", 0)
        nanos = raw.get("nanos", 0)
        if isinstance(seconds, (int, float)) and isinstance(nanos, (int, float)):
            return float(seconds) + float(nanos) / 1_000_000_000.0
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, str):
        match = _DELAY_STRING_PATTERN.fullmatch(raw.strip())
        if match:
            return float(match.group(1)) / (1000.0 if match.group(2) == "ms" else 1.0)
    return None


def extract_retry_delay_sec(exc: BaseException) -> float | None:
    """Extract the server-suggested retry delay (seconds) from a Gemini 429 error, if present."""
    structured = _parse_delay_value(_find_key(getattr(exc, "details", None), "retryDelay"))
    if structured is not None:
        return structured
    match = _RETRY_DELAY_TEXT_PATTERN.search(_error_text(exc))
    if match is None:
        return None
    return float(match.group(1)) / (1000.0 if match.group(2).lower() == "ms" else 1.0)


def _classify_rate_limit(exc: BaseException) -> ErrorClassification:
    delay = extract_retry_delay_sec(exc)
    is_daily = _DAILY_QUOTA_MARKER in _error_text(exc).lower()
    if is_daily or (delay is not None and delay > SHORT_RETRY_DELAY_LIMIT_SEC):
        return ErrorClassification(GeminiErrorKind.QUOTA_EXHAUSTED, delay, _HTTP_TOO_MANY_REQUESTS)
    return ErrorClassification(GeminiErrorKind.RATE_LIMITED, delay, _HTTP_TOO_MANY_REQUESTS)


def classify_gemini_error(exc: BaseException) -> ErrorClassification:
    """Map a Gemini/HTTP exception to a retry class.

    * 429 with a daily (``PerDay``) quota or ``retryDelay`` > 60 s -> ``QUOTA_EXHAUSTED``
    * other 429 -> ``RATE_LIMITED`` (retry honoring ``retryDelay``)
    * 500/502/503/504/408, timeouts and transport errors -> ``TRANSIENT``
    * any other HTTP status (400, 401, 403, 404, ...) -> ``PERMANENT``
    * exceptions that carry no HTTP status -> ``UNKNOWN`` (never retried here)
    """
    status = _status_code_of(exc)
    if status == _HTTP_TOO_MANY_REQUESTS:
        return _classify_rate_limit(exc)
    if status is not None:
        kind = (
            GeminiErrorKind.TRANSIENT
            if status in _TRANSIENT_STATUS_CODES
            else GeminiErrorKind.PERMANENT
        )
        return ErrorClassification(kind, None, status)
    if isinstance(exc, (TimeoutError, ConnectionError, httpx.TransportError)):
        return ErrorClassification(GeminiErrorKind.TRANSIENT)
    return ErrorClassification(GeminiErrorKind.UNKNOWN)


class RpmPacer:
    """Per-model requests-per-minute token bucket with a burst of one token.

    Calls are spaced ``60 / rpm`` seconds apart. Concurrent callers reserve consecutive slots
    under a lock and then sleep outside it, so many threads queue fairly without busy waiting.
    """

    def __init__(
        self,
        rpm: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if rpm < 1:
            raise ValueError("rpm must be at least 1.")
        self._interval_sec = 60.0 / rpm
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def limit_rpm(self, rpm: int) -> None:
        """Lower the allowed rate to ``rpm`` when that is stricter than the current rate."""
        if rpm < 1:
            raise ValueError("rpm must be at least 1.")
        with self._lock:
            self._interval_sec = max(self._interval_sec, 60.0 / rpm)

    def acquire(self) -> float:
        """Block until a call slot is available and return the seconds waited."""
        with self._lock:
            now = self._clock()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval_sec
        wait_sec = slot - now
        if wait_sec > 0.0:
            self._sleep(wait_sec)
        return max(0.0, wait_sec)


_SHARED_PACERS: dict[str, RpmPacer] = {}
_SHARED_PACERS_LOCK = threading.Lock()


def normalize_model_name(model: str) -> str:
    """Return the key under which a model's quota is shared (case- and ``models/``-insensitive)."""
    return model.strip().lower().removeprefix("models/")


def shared_pacer(
    model: str,
    rpm: int,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> RpmPacer:
    """Return the process-wide pacer for ``model``, creating it on first use.

    Quotas are per model, so every slot (Pass 1, verifier, Pass 2) using the same model shares one
    pacer. When slots configure different RPM values for one model, the strictest (minimum) RPM
    wins regardless of creation order.
    """
    key = normalize_model_name(model)
    with _SHARED_PACERS_LOCK:
        pacer = _SHARED_PACERS.get(key)
        if pacer is None:
            pacer = _SHARED_PACERS[key] = RpmPacer(rpm, sleep=sleep)
        else:
            pacer.limit_rpm(rpm)
        return pacer


def reset_shared_pacers() -> None:
    """Forget all shared pacers (test isolation)."""
    with _SHARED_PACERS_LOCK:
        _SHARED_PACERS.clear()


class CircuitBreaker:
    """Thread-safe latch that, once opened, refuses further calls for the rest of the job."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._reason: BreakerReason | None = None
        self._detail = ""

    @property
    def is_open(self) -> bool:
        return self._reason is not None

    @property
    def reason(self) -> BreakerReason | None:
        return self._reason

    @property
    def detail(self) -> str:
        return self._detail

    def trip(self, reason: BreakerReason, detail: str = "") -> bool:
        """Open the breaker; return True only for the call that actually opened it."""
        with self._lock:
            if self._reason is not None:
                return False
            self._reason = reason
            self._detail = detail[:_MAX_DETAIL_CHARS]
        logger.warning("Gemini circuit breaker '%s' opened (%s): %s", self.name, reason, detail)
        return True

    def raise_if_open(self) -> None:
        reason = self._reason
        if reason is not None:
            raise GeminiCallBlockedError(self.name, reason, self._detail)


class JobBudget:
    """Per-job Gemini call-count and estimated-cost ceilings (``None`` means unlimited)."""

    def __init__(self, max_calls: int | None, max_cost_usd: float | None) -> None:
        self.max_calls = max_calls
        self.max_cost_usd = max_cost_usd
        self._lock = threading.Lock()
        self._calls = 0
        self._cost_usd = 0.0

    @property
    def calls(self) -> int:
        return self._calls

    @property
    def estimated_cost_usd(self) -> float:
        return self._cost_usd

    def try_reserve_call(self) -> str | None:
        """Reserve one call; return a description of the exceeded limit, or None when allowed."""
        with self._lock:
            if self.max_cost_usd is not None and self._cost_usd >= self.max_cost_usd:
                return self._cost_excess()
            if self.max_calls is not None and self._calls >= self.max_calls:
                return f"{self._calls} calls reached the GEMINI_MAX_CALLS_PER_JOB limit"
            self._calls += 1
            return None

    def excess_of(self, calls: int) -> str | None:
        """Describe the limit that a number of further calls would break, or return ``None``."""
        with self._lock:
            if self.max_cost_usd is not None and self._cost_usd >= self.max_cost_usd:
                return self._cost_excess()
            if self.max_calls is not None and self._calls + calls > self.max_calls:
                return (
                    f"{calls} more calls after {self._calls} would exceed the "
                    f"GEMINI_MAX_CALLS_PER_JOB limit of {self.max_calls}"
                )
            return None

    def _cost_excess(self) -> str:
        return (
            f"estimated cost ${self._cost_usd:.4f} reached the "
            f"GEMINI_MAX_ESTIMATED_COST_USD limit of ${self.max_cost_usd:.2f}"
        )

    def add_call(self) -> None:
        """Count a call that was made without a reservation, such as a request of a batch job."""
        with self._lock:
            self._calls += 1

    def add_cost(self, cost_usd: float) -> None:
        with self._lock:
            self._cost_usd += max(0.0, cost_usd)

    def raise_limits(
        self,
        max_calls: int | None = None,
        max_cost_usd: float | None = None,
    ) -> None:
        """Raise the ceilings monotonically; limits never decrease through this method.

        Args:
            max_calls: New call ceiling; applied only when higher than the current one.
            max_cost_usd: New estimated-cost ceiling; applied only when higher than the current one.

        ``None`` arguments are ignored, and an unlimited (``None``) current limit stays unlimited.
        """
        with self._lock:
            if max_calls is not None and self.max_calls is not None:
                self.max_calls = max(self.max_calls, max_calls)
            if max_cost_usd is not None and self.max_cost_usd is not None:
                self.max_cost_usd = max(self.max_cost_usd, max_cost_usd)


class GeminiJobScope:
    """Job-scoped breaker and budget state shared by every Gemini slot during one job."""

    def __init__(
        self,
        max_calls: int | None = None,
        max_cost_usd: float | None = None,
    ) -> None:
        self.budget = JobBudget(max_calls, max_cost_usd)
        self.budget_breaker = CircuitBreaker("budget")
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()

    def breaker_for(self, slot: str) -> CircuitBreaker:
        with self._lock:
            return self._breakers.setdefault(slot, CircuitBreaker(slot))

    def open_breakers(self) -> list[CircuitBreaker]:
        """Return every breaker (slot breakers and the budget breaker) that is currently open."""
        with self._lock:
            candidates = [*self._breakers.values(), self.budget_breaker]
        return [breaker for breaker in candidates if breaker.is_open]


_CURRENT_SCOPE: ContextVar[GeminiJobScope | None] = ContextVar("gemini_job_scope", default=None)


def current_job_scope() -> GeminiJobScope | None:
    """Return the job scope bound to the current execution context, if any."""
    return _CURRENT_SCOPE.get()


@contextmanager
def job_scope(scope: GeminiJobScope) -> Iterator[GeminiJobScope]:
    """Bind ``scope`` for the duration of a job so all Gemini calls share its breakers/budget."""
    token = _CURRENT_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _CURRENT_SCOPE.reset(token)


def _protocol_rpm(settings: Settings) -> int:
    """Requests per minute of the protocol slot, derived from the slots sharing its model.

    :func:`shared_pacer` keeps the strictest rate ever requested for a model, so a protocol
    request must not bring a lower rate of its own: it would slow Pass 2 or the fast verifier
    down for the rest of the process. The verifier slots only count while the verifier is enabled,
    because a disabled verifier never requests its rate. A model used by no other slot gets the
    Pass 1 rate.
    """
    target = normalize_model_name(settings.gemini_protocol_model)
    slots: list[tuple[str | None, int]] = [
        (settings.gemini_pass1_model, settings.gemini_pass1_rpm),
        (settings.gemini_pass2_model, settings.gemini_pass2_rpm),
    ]
    if settings.verifier_enabled:
        slots += [
            (settings.gemini_verifier_model, settings.gemini_pass1_rpm),
            (settings.gemini_verifier_fast_model, settings.gemini_verifier_fast_rpm),
        ]
    shared = [rpm for model, rpm in slots if normalize_model_name(model or "") == target]
    return min(shared, default=settings.gemini_pass1_rpm)


class GeminiResilience:
    """Wraps Gemini API calls of one model slot with pacing, retries, and breakers."""

    def __init__(
        self,
        slot: str,
        model: str,
        *,
        rpm: int | None = None,
        max_retries: int = 3,
        retry_base_sec: float = 2.0,
        pricing_table: Mapping[str, Mapping[str, float]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
        pacer: RpmPacer | None = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative.")
        if retry_base_sec <= 0:
            raise ValueError("retry_base_sec must be positive.")
        self.slot = slot
        self.model = model
        self._max_retries = max_retries
        self._retry_base_sec = retry_base_sec
        self._pricing_table = pricing_table or parse_gemini_model_pricing(None)
        self._sleep = sleep
        self._rng = rng
        self._pacer = pacer or (shared_pacer(model, rpm, sleep=sleep) if rpm else None)
        self._fallback_scope = GeminiJobScope()

    @classmethod
    def from_settings(cls, settings: Settings, slot: str) -> GeminiResilience:
        """Build the resilience guard for ``slot``.

        Args:
            settings: Supplies the slot's model, RPM, retry policy and pricing.
            slot: ``pass1``, ``verifier``, ``verifier_fast``, ``pass2`` or ``protocol``.

        Raises:
            ValueError: ``slot`` is unknown, or it is ``verifier_fast`` while no fast verifier
                model is configured.
        """
        models: dict[str, tuple[str | None, int]] = {
            "pass1": (settings.gemini_pass1_model, settings.gemini_pass1_rpm),
            VERIFIER_SLOT: (settings.gemini_verifier_model, settings.gemini_pass1_rpm),
            VERIFIER_FAST_SLOT: (
                settings.gemini_verifier_fast_model,
                settings.gemini_verifier_fast_rpm,
            ),
            "pass2": (settings.gemini_pass2_model, settings.gemini_pass2_rpm),
            PROTOCOL_SLOT: (settings.gemini_protocol_model, _protocol_rpm(settings)),
        }
        if slot not in models:
            raise ValueError(f"Unknown Gemini slot '{slot}'. Expected one of {sorted(models)}.")
        model, rpm = models[slot]
        if model is None:
            raise ValueError(
                f"Gemini slot '{slot}' has no model: GEMINI_VERIFIER_FAST_MODEL is not set."
            )
        return cls(
            slot,
            model,
            rpm=rpm,
            max_retries=settings.gemini_max_retries,
            retry_base_sec=settings.gemini_retry_base_sec,
            pricing_table=settings.resolved_gemini_model_pricing,
        )

    def backoff_delay(self, attempt: int, retry_after_sec: float | None = None) -> float:
        """Return the jittered delay before retry number ``attempt`` (0-based).

        A server-provided ``retry_after_sec`` is honored as a lower bound plus a little jitter;
        otherwise the delay grows exponentially from ``retry_base_sec`` with 50-100% jitter.
        """
        if retry_after_sec is not None:
            return max(0.0, retry_after_sec) + self._rng() * min(1.0, self._retry_base_sec)
        exponential = min(MAX_BACKOFF_SEC, self._retry_base_sec * (2.0**attempt))
        return exponential * (0.5 + 0.5 * self._rng())

    def call[T](
        self,
        fn: Callable[[], T],
        *,
        paced: bool = True,
        counted: bool = True,
        label: str = GENERATE_CONTENT_LABEL,
        redacted_secrets: Collection[str] = (),
    ) -> T:
        """Run ``fn`` (one Gemini API request) under pacing, retry, and breaker policies.

        Args:
            fn: Zero-argument callable performing a single API request.
            paced: Apply the per-model RPM pacer before each attempt.
            counted: Count each attempt (and the response cost) against the job budget.
            label: Operation name used in retry and exhaustion logs (e.g. ``files.upload``).
            redacted_secrets: Values removed from upstream error text before it is logged, stored
                in the breaker or raised.

        Returns:
            The value returned by ``fn``.

        Raises:
            GeminiCallBlockedError: A breaker is open or the failure was non-retryable.
            GeminiRetriesExhaustedError: A retriable failure persisted through all retries.
        """
        scope = current_job_scope() or self._fallback_scope
        breaker = scope.breaker_for(self.slot)
        attempt = 0
        while True:
            # Fail fast before queueing on the pacer, then re-check after the (possibly long)
            # wait: a breaker may have opened meanwhile, and the budget is only reserved at the
            # moment of dispatch so blocked queued calls never burn it.
            self._raise_if_blocked(scope, breaker)
            if paced and self._pacer is not None:
                self._pacer.acquire()
            self._reserve_dispatch(scope, breaker, counted)
            try:
                response = fn()
            except Exception as exc:
                delay, diagnostics = self._delay_for_failure(
                    exc, attempt, breaker, label, redacted_secrets
                )
                logger.warning(
                    "Gemini %s %s call failed (status=%s, kind=%s, retryDelay=%s): %s; "
                    "retry %d/%d in %.1fs.",
                    self.slot,
                    label,
                    diagnostics.status_text,
                    diagnostics.kind.value,
                    diagnostics.retry_delay_text,
                    diagnostics.detail,
                    attempt + 1,
                    self._max_retries,
                    delay,
                )
                self._sleep(delay)
                attempt += 1
                continue
            if counted:
                self._record_usage(scope, extract_usage_metadata(response))
            return response

    def require_budget(self, calls: int) -> None:
        """Check before a batch job is created that the job budget covers its requests.

        A batch job that is too large costs nothing, so a smaller one may still follow.

        Args:
            calls: Number of requests of the batch job.

        Raises:
            GeminiCallBlockedError: The budget is used up, or would be exceeded.
        """
        scope = current_job_scope() or self._fallback_scope
        scope.budget_breaker.raise_if_open()
        exceeded = scope.budget.excess_of(calls)
        if exceeded is not None:
            raise GeminiCallBlockedError(self.slot, BreakerReason.BUDGET_EXCEEDED, exceeded)

    def record_batch_answer(self, usage: GeminiTokenUsage | None) -> None:
        """Count one answer of a batch job against the job budget, at the price of its tier.

        The answers are paid for when they arrive, so they are never refused here. What they cost
        can only keep later calls of the job from being made.

        Args:
            usage: Usage of the answer, tagged as a batch; ``None`` if the answer has none.
        """
        scope = current_job_scope() or self._fallback_scope
        scope.budget.add_call()
        self._record_usage(scope, usage)

    @staticmethod
    def _raise_if_blocked(scope: GeminiJobScope, breaker: CircuitBreaker) -> None:
        scope.budget_breaker.raise_if_open()
        breaker.raise_if_open()

    def _reserve_dispatch(
        self, scope: GeminiJobScope, breaker: CircuitBreaker, counted: bool
    ) -> None:
        self._raise_if_blocked(scope, breaker)
        if not counted:
            return
        exceeded = scope.budget.try_reserve_call()
        if exceeded is not None:
            scope.budget_breaker.trip(BreakerReason.BUDGET_EXCEEDED, exceeded)
            scope.budget_breaker.raise_if_open()

    def _delay_for_failure(
        self,
        exc: Exception,
        attempt: int,
        breaker: CircuitBreaker,
        label: str = GENERATE_CONTENT_LABEL,
        redacted_secrets: Collection[str] = (),
    ) -> tuple[float, FailureDiagnostics]:
        """Return the backoff before the next attempt and the failure's diagnostics.

        Raises:
            Exception: ``exc`` itself when it is not a recognizable Gemini/HTTP failure.
            GeminiCallBlockedError: The failure is non-retryable; the slot breaker is opened.
            GeminiRetriesExhaustedError: Every allowed retry was used (logged at ``ERROR``).
        """
        classification = classify_gemini_error(exc)
        kind = classification.kind
        if kind is GeminiErrorKind.UNKNOWN:
            raise exc
        if kind in (GeminiErrorKind.PERMANENT, GeminiErrorKind.QUOTA_EXHAUSTED):
            self._trip_breaker_and_raise(exc, classification, breaker, redacted_secrets)
        diagnostics = FailureDiagnostics.describe(exc, classification, redacted_secrets)
        if attempt >= self._max_retries:
            self._log_retries_exhausted(label, diagnostics)
            raise GeminiRetriesExhaustedError(
                f"Gemini {self.slot} {label} call failed after {self._max_retries} retries: "
                f"{redact_secrets(str(exc), redacted_secrets)}"
            ) from exc
        return self.backoff_delay(attempt, classification.retry_after_sec), diagnostics

    def _trip_breaker_and_raise(
        self,
        exc: Exception,
        classification: ErrorClassification,
        breaker: CircuitBreaker,
        redacted_secrets: Collection[str] = (),
    ) -> None:
        reason = (
            BreakerReason.QUOTA_EXHAUSTED
            if classification.kind is GeminiErrorKind.QUOTA_EXHAUSTED
            else BreakerReason.API_ERROR
        )
        # The breaker logs and stores this text, so it is redacted before it gets there.
        detail = redact_secrets(f"HTTP {classification.status_code}: {exc}", redacted_secrets)
        breaker.trip(reason, detail)
        raise GeminiCallBlockedError(self.slot, reason, detail[:_MAX_DETAIL_CHARS]) from exc

    def _log_retries_exhausted(self, label: str, diagnostics: FailureDiagnostics) -> None:
        logger.error(
            "Gemini %s %s call retries exhausted (status=%s, kind=%s, retryDelay=%s): %s; "
            "gave up after %d retries.",
            self.slot,
            label,
            diagnostics.status_text,
            diagnostics.kind.value,
            diagnostics.retry_delay_text,
            diagnostics.detail,
            self._max_retries,
        )

    def _record_usage(self, scope: GeminiJobScope, usage: GeminiTokenUsage | None) -> None:
        if usage is None:
            return
        scope.budget.add_cost(estimate_call_cost_usd(self.model, usage, self._pricing_table))
        max_cost = scope.budget.max_cost_usd
        if max_cost is not None and scope.budget.estimated_cost_usd >= max_cost:
            scope.budget_breaker.trip(
                BreakerReason.BUDGET_EXCEEDED,
                f"estimated cost ${scope.budget.estimated_cost_usd:.4f} reached "
                f"the ${max_cost:.2f} limit",
            )
