"""Offline tests for the shared Gemini resilience layer (pacing, retries, breakers, budget)."""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors as genai_errors

from video_analyzer.config import Settings
from video_analyzer.gemini.resilience import (
    _MAX_DETAIL_CHARS,
    FILES_UPLOAD_LABEL,
    BreakerReason,
    FailureDiagnostics,
    GeminiCallBlockedError,
    GeminiErrorKind,
    GeminiJobScope,
    GeminiResilience,
    GeminiRetriesExhaustedError,
    JobBudget,
    RpmPacer,
    classify_gemini_error,
    current_job_scope,
    extract_retry_delay_sec,
    job_scope,
    normalize_model_name,
)
from video_analyzer.schemas.draft import GeminiTokenUsage


def _api_error(code: int, status: str, *, delay: str | None = None, quota_id: str = "", msg=""):
    details: list[dict] = []
    if quota_id:
        details.append({"violations": [{"quotaId": quota_id}]})
    if delay is not None:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay})
    body = {"error": {"code": code, "message": msg or status, "status": status, "details": details}}
    error_cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return error_cls(code, body)


def _usage_response(prompt: int = 0, candidates: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=prompt,
            candidates_token_count=candidates,
            thoughts_token_count=0,
            cached_content_token_count=None,
            total_token_count=prompt + candidates,
        )
    )


class _Recorder:
    """Records sleep durations instead of sleeping."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def _resilience(recorder: _Recorder, **kwargs) -> GeminiResilience:
    kwargs.setdefault("max_retries", 3)
    kwargs.setdefault("retry_base_sec", 2.0)
    return GeminiResilience("pass1", "gemini-4-hydrogen", sleep=recorder, rng=lambda: 0.0, **kwargs)


# ------------------------------------------------------------------ classification


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
def test_non_retryable_http_errors_are_permanent(status_code: int) -> None:
    error = _api_error(status_code, "INVALID_ARGUMENT")
    assert classify_gemini_error(error).kind is GeminiErrorKind.PERMANENT


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
def test_server_errors_are_transient(status_code: int) -> None:
    assert classify_gemini_error(_api_error(status_code, "UNAVAILABLE")).kind is (
        GeminiErrorKind.TRANSIENT
    )


def test_timeouts_and_transport_errors_are_transient_but_plain_errors_are_unknown() -> None:
    for exc in (TimeoutError("t"), ConnectionError("c"), httpx.ReadTimeout("slow")):
        assert classify_gemini_error(exc).kind is GeminiErrorKind.TRANSIENT
    assert classify_gemini_error(ValueError("bad arg")).kind is GeminiErrorKind.UNKNOWN


def test_short_per_minute_429_is_rate_limited_and_honors_server_delay() -> None:
    error = _api_error(
        429,
        "RESOURCE_EXHAUSTED",
        delay="37s",
        quota_id="GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
    )
    classification = classify_gemini_error(error)
    assert classification.kind is GeminiErrorKind.RATE_LIMITED
    assert classification.retry_after_sec == 37.0
    assert classification.status_code == 429


def test_daily_or_long_delay_429_is_quota_exhausted() -> None:
    daily = _api_error(
        429, "RESOURCE_EXHAUSTED", quota_id="GenerateRequestsPerDayPerProjectPerModel-FreeTier"
    )
    assert classify_gemini_error(daily).kind is GeminiErrorKind.QUOTA_EXHAUSTED

    long_delay = _api_error(429, "RESOURCE_EXHAUSTED", delay="3600s")
    assert classify_gemini_error(long_delay).kind is GeminiErrorKind.QUOTA_EXHAUSTED

    boundary = _api_error(429, "RESOURCE_EXHAUSTED", delay="60s")
    assert classify_gemini_error(boundary).kind is GeminiErrorKind.RATE_LIMITED


def test_retry_delay_is_parsed_from_structured_details_and_message_text() -> None:
    assert extract_retry_delay_sec(_api_error(429, "RESOURCE_EXHAUSTED", delay="1.5s")) == 1.5
    assert extract_retry_delay_sec(
        _api_error(429, "RESOURCE_EXHAUSTED", msg="Quota exceeded. Please retry in 12.5s.")
    ) == pytest.approx(12.5)
    assert extract_retry_delay_sec(_api_error(429, "RESOURCE_EXHAUSTED")) is None


# ------------------------------------------------------------------------ pacer


def test_rpm_pacer_spaces_calls_evenly_and_never_waits_when_idle() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    pacer = RpmPacer(rpm=60, clock=lambda: now[0], sleep=fake_sleep)
    assert pacer.acquire() == 0.0  # first call is immediate
    assert pacer.acquire() == pytest.approx(1.0)
    assert pacer.acquire() == pytest.approx(1.0)
    assert sleeps == [pytest.approx(1.0), pytest.approx(1.0)]

    now[0] += 30.0  # idle time does not bank extra burst capacity
    assert pacer.acquire() == 0.0
    assert pacer.acquire() == pytest.approx(1.0)

    with pytest.raises(ValueError):
        RpmPacer(rpm=0)


def test_rpm_pacer_reserves_distinct_slots_for_concurrent_threads() -> None:
    now = [0.0]
    pacer = RpmPacer(rpm=120, clock=lambda: now[0], sleep=lambda _: None)
    waits: list[float] = []
    lock = threading.Lock()

    def worker() -> None:
        wait = pacer.acquire()
        with lock:
            waits.append(wait)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(waits) == [pytest.approx(w) for w in (0.0, 0.5, 1.0, 1.5)]


def test_pass_rpm_defaults_per_slot_come_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GEMINI_PASS1_RPM", "GEMINI_PASS2_RPM", "GEMINI_PASS2_MODEL"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    pass1 = GeminiResilience.from_settings(settings, "pass1")
    pass2 = GeminiResilience.from_settings(settings, "pass2")
    assert (settings.gemini_pass1_rpm, settings.gemini_pass2_rpm) == (10, 120)
    assert pass1._pacer._interval_sec == pytest.approx(6.0)
    assert pass2._pacer._interval_sec == pytest.approx(0.5)
    assert pass2.model == "gemini-3.8-flash"
    with pytest.raises(ValueError, match="Unknown Gemini slot"):
        GeminiResilience.from_settings(settings, "nope")


def test_call_is_paced_before_every_attempt() -> None:
    now = [0.0]
    recorder = _Recorder()

    def fake_sleep(seconds: float) -> None:
        recorder(seconds)
        now[0] += seconds

    pacer = RpmPacer(rpm=30, clock=lambda: now[0], sleep=fake_sleep)
    resilience = GeminiResilience(
        "pass1", "m", pacer=pacer, max_retries=2, retry_base_sec=0.001, sleep=lambda _: None
    )
    attempts = iter([_api_error(503, "UNAVAILABLE"), None])

    def flaky():
        error = next(attempts)
        if error is not None:
            raise error
        return "ok"

    assert resilience.call(flaky) == "ok"
    assert recorder.sleeps == [pytest.approx(2.0)], "second attempt waited for its pacer slot"


# ----------------------------------------------------------------------- retries


def test_503_is_retried_with_exponential_jittered_backoff_then_succeeds() -> None:
    recorder = _Recorder()
    resilience = _resilience(recorder)  # rng=0 -> delay = exponential * 0.5
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 4:
            raise _api_error(503, "UNAVAILABLE")
        return "ok"

    assert resilience.call(flaky) == "ok"
    assert attempts["n"] == 4
    assert recorder.sleeps == [pytest.approx(1.0), pytest.approx(2.0), pytest.approx(4.0)]


def test_backoff_is_jittered_between_half_and_full_exponential_delay() -> None:
    low = GeminiResilience("pass1", "m", retry_base_sec=2.0, rng=lambda: 0.0)
    high = GeminiResilience("pass1", "m", retry_base_sec=2.0, rng=lambda: 1.0)
    assert low.backoff_delay(2) == pytest.approx(4.0)
    assert high.backoff_delay(2) == pytest.approx(8.0)
    assert low.backoff_delay(20) == pytest.approx(30.0)  # capped at 60s * 0.5 jitter


def test_short_429_honors_server_retry_delay() -> None:
    recorder = _Recorder()
    resilience = _resilience(recorder)
    attempts = {"n": 0}

    def rate_limited():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _api_error(
                429,
                "RESOURCE_EXHAUSTED",
                delay="12s",
                quota_id="GenerateRequestsPerMinutePerProjectPerModel",
            )
        return "ok"

    assert resilience.call(rate_limited) == "ok"
    assert recorder.sleeps[0] >= 12.0
    assert recorder.sleeps[0] <= 12.0 + 1.0 + 1e-9


def test_retries_exhausted_raises_without_opening_the_breaker() -> None:
    recorder = _Recorder()
    resilience = _resilience(recorder, max_retries=2)
    scope = GeminiJobScope()
    calls = {"n": 0}

    def always_503():
        calls["n"] += 1
        raise _api_error(503, "UNAVAILABLE")

    with job_scope(scope), pytest.raises(GeminiRetriesExhaustedError):
        resilience.call(always_503)
    assert calls["n"] == 3
    assert len(recorder.sleeps) == 2
    assert scope.open_breakers() == []


@pytest.mark.parametrize(
    ("error", "expected_reason"),
    [
        (_api_error(400, "INVALID_ARGUMENT"), BreakerReason.API_ERROR),
        (_api_error(401, "UNAUTHENTICATED"), BreakerReason.API_ERROR),
        (_api_error(403, "PERMISSION_DENIED"), BreakerReason.API_ERROR),
        (
            _api_error(429, "RESOURCE_EXHAUSTED", quota_id="GenerateRequestsPerDayPerModel"),
            BreakerReason.QUOTA_EXHAUSTED,
        ),
        (_api_error(429, "RESOURCE_EXHAUSTED", delay="900s"), BreakerReason.QUOTA_EXHAUSTED),
    ],
)
def test_non_retryable_errors_get_zero_retries_and_open_the_breaker(
    error: Exception, expected_reason: BreakerReason
) -> None:
    recorder = _Recorder()
    resilience = _resilience(recorder)
    scope = GeminiJobScope()
    calls = {"n": 0}

    def failing():
        calls["n"] += 1
        raise error

    with job_scope(scope):
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            resilience.call(failing)
        assert exc_info.value.reason is expected_reason
        assert exc_info.value.__cause__ is error
        assert calls["n"] == 1
        assert recorder.sleeps == []

        # Subsequent calls are refused immediately without touching the API.
        with pytest.raises(GeminiCallBlockedError) as blocked:
            resilience.call(failing)
        assert blocked.value.reason is expected_reason
        assert calls["n"] == 1
        assert [b.name for b in scope.open_breakers()] == ["pass1"]


def test_unknown_exceptions_propagate_unchanged_without_retry_or_breaker() -> None:
    recorder = _Recorder()
    resilience = _resilience(recorder)
    scope = GeminiJobScope()

    def broken():
        raise ValueError("malformed request object")

    with job_scope(scope), pytest.raises(ValueError, match="malformed"):
        resilience.call(broken)
    assert recorder.sleeps == []
    assert scope.open_breakers() == []


def test_breaker_is_per_slot_but_budget_is_shared() -> None:
    scope = GeminiJobScope(max_calls=3)
    recorder = _Recorder()
    pass1 = _resilience(recorder)
    pass2 = GeminiResilience("pass2", "m", sleep=recorder)

    with job_scope(scope):
        with pytest.raises(GeminiCallBlockedError):
            pass1.call(lambda: (_ for _ in ()).throw(_api_error(403, "PERMISSION_DENIED")))
        # The Pass 2 slot is not affected by the Pass 1 breaker, but spends the shared budget.
        assert pass2.call(lambda: "ok") == "ok"
        assert pass2.call(lambda: "ok") == "ok"
        assert scope.budget.calls == 3
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            pass2.call(lambda: "never")
        assert exc_info.value.reason is BreakerReason.BUDGET_EXCEEDED


# ------------------------------------------------------------------------ budget


def test_max_calls_per_job_is_enforced_and_counts_every_attempt() -> None:
    recorder = _Recorder()
    resilience = _resilience(recorder)
    scope = GeminiJobScope(max_calls=3)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _api_error(503, "UNAVAILABLE")
        return "ok"

    with job_scope(scope):
        assert resilience.call(flaky) == "ok"  # 2 attempts
        assert resilience.call(lambda: "ok") == "ok"  # 3rd
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            resilience.call(lambda: "blocked")
    assert exc_info.value.reason is BreakerReason.BUDGET_EXCEEDED
    assert "GEMINI_MAX_CALLS_PER_JOB" in exc_info.value.detail
    assert scope.budget.calls == 3
    assert [b.name for b in scope.open_breakers()] == ["budget"]


def test_max_estimated_cost_is_enforced_from_response_usage() -> None:
    resilience = _resilience(
        _Recorder(),
        pricing_table={"gemini-4-hydrogen": {"input": 0.50, "output": 3.00}},  # per 1M tokens
    )
    scope = GeminiJobScope(max_cost_usd=1.0)
    expensive = _usage_response(prompt=1_000_000, candidates=100_000)  # $0.50 + $0.30 = $0.80

    with job_scope(scope):
        resilience.call(lambda: expensive)
        assert scope.budget.estimated_cost_usd == pytest.approx(0.8)
        resilience.call(lambda: expensive)  # crosses the $1.00 ceiling after this response
        assert scope.budget.estimated_cost_usd == pytest.approx(1.6)
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            resilience.call(lambda: expensive)
    assert exc_info.value.reason is BreakerReason.BUDGET_EXCEEDED
    assert "estimated cost" in exc_info.value.detail
    assert scope.budget.calls == 2


def test_unpriced_models_and_missing_usage_do_not_trip_the_cost_breaker() -> None:
    scope = GeminiJobScope(max_cost_usd=0.0001)
    unpriced = GeminiResilience("pass2", "totally-unknown-model")
    with job_scope(scope):
        unpriced.call(lambda: _usage_response(prompt=9_000_000, candidates=9_000_000))
        unpriced.call(lambda: SimpleNamespace(usage_metadata=None))
        unpriced.call(lambda: "plain")
    assert scope.budget.estimated_cost_usd == 0.0
    assert scope.open_breakers() == []


def test_uncounted_calls_skip_the_budget_and_are_not_paced() -> None:
    scope = GeminiJobScope(max_calls=1)
    now = [0.0]
    pacer = RpmPacer(rpm=1, clock=lambda: now[0], sleep=lambda s: pytest.fail("must not pace"))
    resilience = GeminiResilience("pass1", "m", pacer=pacer)
    with job_scope(scope):
        for _ in range(3):
            assert resilience.call(lambda: "upload", paced=False, counted=False) == "upload"
    assert scope.budget.calls == 0


def test_job_scope_isolates_concurrent_jobs_and_restores_previous_scope() -> None:
    assert current_job_scope() is None
    outer, inner = GeminiJobScope(max_calls=1), GeminiJobScope(max_calls=1)
    resilience = _resilience(_Recorder())
    with job_scope(outer):
        resilience.call(lambda: "ok")
        with job_scope(inner):
            assert current_job_scope() is inner
            resilience.call(lambda: "ok")  # inner scope has its own budget
        assert current_job_scope() is outer
        with pytest.raises(GeminiCallBlockedError):
            resilience.call(lambda: "ok")
    assert current_job_scope() is None


# ------------------------------------------------------- shared pacer and dispatch recheck


def test_pacers_are_shared_process_wide_per_normalized_model_with_minimum_rpm() -> None:
    first = GeminiResilience("pass1", "Gemini-4-Hydrogen", rpm=60)
    verifier = GeminiResilience("verifier", " models/gemini-4-hydrogen ", rpm=30)
    looser = GeminiResilience("pass1", "gemini-4-hydrogen", rpm=120)
    other = GeminiResilience("pass2", "gemini-3.5-flash-lite", rpm=120)

    assert first._pacer is verifier._pacer is looser._pacer
    assert first._pacer is not None
    assert first._pacer._interval_sec == pytest.approx(2.0), "the strictest RPM wins"
    assert other._pacer is not first._pacer
    assert other._pacer is not None
    assert other._pacer._interval_sec == pytest.approx(0.5)
    assert normalize_model_name("MODELS/Gemini-4-Hydrogen ") == "gemini-4-hydrogen"


def test_breaker_opened_while_queued_on_the_pacer_blocks_dispatch_without_burning_budget() -> None:
    scope = GeminiJobScope(max_calls=5)

    class TrippingPacer:
        def acquire(self) -> float:
            # Another call opens the slot breaker while this one is waiting for its slot.
            scope.breaker_for("pass1").trip(BreakerReason.API_ERROR, "HTTP 403")
            return 0.0

    resilience = GeminiResilience("pass1", "m", pacer=TrippingPacer())  # type: ignore[arg-type]
    calls: list[int] = []

    with job_scope(scope), pytest.raises(GeminiCallBlockedError) as exc_info:
        resilience.call(lambda: calls.append(1))

    assert exc_info.value.reason is BreakerReason.API_ERROR
    assert calls == [], "the request must not be dispatched"
    assert scope.budget.calls == 0, "queued calls blocked by a breaker do not burn budget"


def test_budget_is_reserved_only_when_the_call_is_dispatched() -> None:
    scope = GeminiJobScope(max_calls=1)
    order: list[str] = []

    class RecordingPacer:
        def acquire(self) -> float:
            order.append(f"acquire(calls={scope.budget.calls})")
            return 0.0

    resilience = GeminiResilience("pass1", "m", pacer=RecordingPacer())  # type: ignore[arg-type]
    with job_scope(scope):
        resilience.call(lambda: order.append("fn") or "ok")

    assert order == ["acquire(calls=0)", "fn"]
    assert scope.budget.calls == 1


# --------------------------------------------------------------- diagnosable logs


def _records(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "video_analyzer.gemini.resilience" and record.levelno == level
    ]


def test_retry_warning_carries_slot_label_status_kind_retry_delay_and_detail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    resilience = _resilience(_Recorder())
    attempts = iter(
        [
            _api_error(
                429,
                "RESOURCE_EXHAUSTED",
                delay="12s",
                quota_id="GenerateRequestsPerMinutePerProjectPerModel",
                msg="Quota exceeded for requests per minute",
            ),
            _api_error(503, "UNAVAILABLE", msg="The model is overloaded"),
            None,
        ]
    )

    def flaky():
        error = next(attempts)
        if error is not None:
            raise error
        return "ok"

    with caplog.at_level(logging.WARNING, logger="video_analyzer.gemini.resilience"):
        assert resilience.call(flaky, label=FILES_UPLOAD_LABEL) == "ok"

    rate_limited, overloaded = _records(caplog, logging.WARNING)
    assert rate_limited.startswith("Gemini pass1 files.upload call failed (")
    assert "status=429" in rate_limited
    assert "kind=rate_limited" in rate_limited
    assert "retryDelay=12.0s" in rate_limited
    assert "ClientError: 429 RESOURCE_EXHAUSTED" in rate_limited
    assert "retry 1/3" in rate_limited
    assert "status=503" in overloaded
    assert "kind=transient" in overloaded
    assert "retryDelay=none" in overloaded
    assert "The model is overloaded" in overloaded
    assert _records(caplog, logging.ERROR) == []


def test_retries_exhausted_is_logged_at_error_with_the_same_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    resilience = _resilience(_Recorder(), max_retries=1)
    long_message = "upstream connect error " * 40

    def always_503():
        raise _api_error(503, "UNAVAILABLE", msg=long_message)

    with (
        caplog.at_level(logging.WARNING, logger="video_analyzer.gemini.resilience"),
        pytest.raises(GeminiRetriesExhaustedError, match="generate_content"),
    ):
        resilience.call(always_503)

    assert len(_records(caplog, logging.WARNING)) == 1
    (exhausted,) = _records(caplog, logging.ERROR)
    assert exhausted.startswith("Gemini pass1 generate_content call retries exhausted (")
    assert "status=503" in exhausted
    assert "kind=transient" in exhausted
    assert "retryDelay=none" in exhausted
    assert "gave up after 1 retries" in exhausted
    detail = exhausted.split("): ", 1)[1].rsplit("; gave up", 1)[0]
    assert detail.startswith("ServerError: 503 UNAVAILABLE")
    assert len(detail) == _MAX_DETAIL_CHARS, "detail is truncated to _MAX_DETAIL_CHARS"


def test_failure_diagnostics_fold_whitespace_and_report_missing_fields_as_none() -> None:
    diagnostics = FailureDiagnostics.describe(
        TimeoutError("read\n   timed out"), classify_gemini_error(TimeoutError("x"))
    )
    assert diagnostics.kind is GeminiErrorKind.TRANSIENT
    assert diagnostics.detail == "TimeoutError: read timed out"
    assert (diagnostics.status_text, diagnostics.retry_delay_text) == ("none", "none")


def test_delay_for_failure_returns_the_delay_with_its_classification() -> None:
    resilience = _resilience(_Recorder())
    error = _api_error(429, "RESOURCE_EXHAUSTED", delay="7s")

    delay, diagnostics = resilience._delay_for_failure(error, 0, GeminiJobScope().breaker_for("x"))

    assert delay == pytest.approx(7.0)  # rng=0 -> no jitter on top of the server delay
    assert diagnostics.kind is GeminiErrorKind.RATE_LIMITED
    assert diagnostics.status_code == 429
    assert diagnostics.retry_after_sec == 7.0


# ------------------------------------------------------------- budget scaling


def test_job_budget_raise_limits_only_ever_raises() -> None:
    budget = JobBudget(max_calls=120, max_cost_usd=3.0)

    budget.raise_limits(max_calls=242, max_cost_usd=4.83)
    assert (budget.max_calls, budget.max_cost_usd) == (242, 4.83)

    budget.raise_limits(max_calls=50, max_cost_usd=1.0)
    assert (budget.max_calls, budget.max_cost_usd) == (242, 4.83), "lower values are ignored"

    budget.raise_limits()
    assert (budget.max_calls, budget.max_cost_usd) == (242, 4.83)

    unlimited = JobBudget(max_calls=None, max_cost_usd=None)
    unlimited.raise_limits(max_calls=10, max_cost_usd=1.0)
    assert (unlimited.max_calls, unlimited.max_cost_usd) == (None, None), "unlimited stays so"


def test_raised_call_limit_lets_more_calls_through_before_the_breaker_trips() -> None:
    scope = GeminiJobScope(max_calls=1)
    scope.budget.raise_limits(max_calls=2)
    resilience = GeminiResilience("pass1", "m")

    with job_scope(scope):
        resilience.call(lambda: "a")
        resilience.call(lambda: "b")
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            resilience.call(lambda: "c")
    assert exc_info.value.reason is BreakerReason.BUDGET_EXCEEDED


def test_secrets_are_redacted_before_the_detail_is_shortened_logged_or_stored(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "TopSecretKey-0123456789"
    # The key crosses the length limit: shortening first would keep its beginning.
    error = httpx.HTTPStatusError(
        "x" * (_MAX_DETAIL_CHARS - len(secret)) + secret,
        request=httpx.Request("POST", "https://gemini.test"),
        response=httpx.Response(403),
    )
    resilience = GeminiResilience("protocol", "m")
    scope = GeminiJobScope()

    def rejected() -> None:
        raise error

    with (
        caplog.at_level(logging.DEBUG, logger="video_analyzer"),
        job_scope(scope),
        pytest.raises(GeminiCallBlockedError) as exc_info,
    ):
        resilience.call(rejected, redacted_secrets=(secret, " "))

    detail = scope.breaker_for("protocol").detail
    assert detail.startswith("HTTP 403")
    for text in (detail, exc_info.value.detail, str(exc_info.value), caplog.text):
        assert "TopSecret" not in text


# ------------------------------------------------------------- answers of a batch job (#291)


def _batch_usage(prompt: int) -> GeminiTokenUsage:
    return GeminiTokenUsage(
        call_count=1,
        prompt_tokens=prompt,
        candidates_tokens=0,
        thoughts_tokens=0,
        total_tokens=prompt,
        is_batch=True,
    )


def test_answers_of_a_batch_spend_the_budget_at_half_the_price() -> None:
    resilience = GeminiResilience("pass1", "m", pricing_table={"m": {"input": 2.0, "output": 1.0}})
    scope = GeminiJobScope(max_cost_usd=1.5)

    with job_scope(scope):
        resilience.record_batch_answer(_batch_usage(1_000_000))
        resilience.record_batch_answer(None)
        assert (scope.budget.calls, scope.budget.estimated_cost_usd) == (2, 1.0)
        resilience.call(lambda: "still allowed")

        # An answer that is already paid for is never refused, but no call may follow it.
        resilience.record_batch_answer(_batch_usage(1_000_000))
        assert scope.budget.estimated_cost_usd == 2.0
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            resilience.call(lambda: "too expensive")

    assert exc_info.value.reason is BreakerReason.BUDGET_EXCEEDED


def test_a_batch_has_to_fit_into_what_is_left_of_the_budget() -> None:
    budget = JobBudget(max_calls=10, max_cost_usd=1.0)
    for _ in range(4):
        budget.add_call()

    assert budget.excess_of(6) is None
    assert "7 more calls after 4" in str(budget.excess_of(7))
    budget.add_cost(1.0)
    assert "GEMINI_MAX_ESTIMATED_COST_USD" in str(budget.excess_of(1))
    assert "GEMINI_MAX_ESTIMATED_COST_USD" in str(budget.try_reserve_call())
    assert JobBudget(max_calls=None, max_cost_usd=None).excess_of(1000) is None


def test_a_batch_that_is_too_large_does_not_block_a_smaller_one() -> None:
    resilience = GeminiResilience("pass2", "gemini-test")

    with job_scope(GeminiJobScope(max_calls=5, max_cost_usd=None)):
        with pytest.raises(GeminiCallBlockedError, match="6 more calls") as caught:
            resilience.require_budget(6)
        resilience.require_budget(5)

    assert caught.value.reason is BreakerReason.BUDGET_EXCEEDED
