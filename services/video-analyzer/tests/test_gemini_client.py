"""Tests for Pass 1 Gemini client response validation."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from video_analyzer.config import Settings
from video_analyzer.gemini.resilience import (
    BreakerReason,
    GeminiCallBlockedError,
    GeminiJobScope,
    GeminiResilience,
    GeminiRetriesExhaustedError,
    job_scope,
)
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.gemini_client import (
    GeminiPass1Analyzer,
    _build_pass1_response_schema,
    _build_video_content,
)
from video_analyzer.pass1.models import Pass1ChunkResult, Pass1RawEvent
from video_analyzer.pass1.prompt_builder import Pass1PromptBuilder
from video_analyzer.pass2.cap_resolver import (
    CapResolutionError,
    CapResolverFactory,
    GeminiCropGridCapResolver,
)
from video_analyzer.pass2.crop_selector import CropCandidate, SelectedCrops
from video_analyzer.pipeline.factory import build_default_orchestrator
from video_analyzer.sport import AnalysisContext


def _build_analyzer_with_response(response: object) -> GeminiPass1Analyzer:
    class FakeFiles:
        @staticmethod
        def upload(file: str):
            return SimpleNamespace(name="files/chunk-0", state=SimpleNamespace(name="ACTIVE"))

        @staticmethod
        def delete(name: str):
            return None

    class FakeModels:
        @staticmethod
        def generate_content(**kwargs):
            return response

    fake_client = SimpleNamespace(files=FakeFiles(), models=FakeModels())
    return GeminiPass1Analyzer(api_key="test-key", client=fake_client)


def test_gemini_pass1_raises_on_empty_response_without_parsed_result(
    monkeypatch: pytest.MonkeyPatch,
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("video_analyzer.pass1.gemini_client.time.sleep", lambda _: None)
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=60.0, path=tmp_path / "c0.mp4")

    analyzer_none = _build_analyzer_with_response(SimpleNamespace(parsed=None, text=None))
    with pytest.raises(RuntimeError, match="empty response"):
        analyzer_none.analyze_chunk(sample_context, chunk)

    analyzer_blank = _build_analyzer_with_response(SimpleNamespace(parsed=None, text="   \n "))
    with pytest.raises(RuntimeError, match="empty response"):
        analyzer_blank.analyze_chunk(sample_context, chunk)


def test_gemini_pass1_accepts_explicit_valid_empty_lists(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=60.0, path=tmp_path / "c0.mp4")

    analyzer_parsed = _build_analyzer_with_response(
        SimpleNamespace(parsed=Pass1ChunkResult(period_events=[], time_anchors=[]), text=None)
    )
    res_parsed = analyzer_parsed.analyze_chunk(sample_context, chunk)
    assert res_parsed.period_events == []
    assert res_parsed.time_anchors == []

    analyzer_json = _build_analyzer_with_response(
        SimpleNamespace(parsed=None, text='{"period_events": [], "time_anchors": []}')
    )
    res_json = analyzer_json.analyze_chunk(sample_context, chunk)
    assert res_json.period_events == []
    assert res_json.time_anchors == []


def _contains_key(obj: object, target_key: str) -> bool:
    if isinstance(obj, dict):
        if target_key in obj:
            return True
        return any(_contains_key(v, target_key) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_key(item, target_key) for item in obj)
    return False


def test_gemini_clients_configure_http_timeout_and_default_free_schemas(
    monkeypatch: pytest.MonkeyPatch,
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    captured_client_kwargs: list[dict[str, object]] = []
    captured_configs: list[object] = []

    class RecordingClient:
        def __init__(self, **kwargs) -> None:
            captured_client_kwargs.append(kwargs)
            self.files = SimpleNamespace(
                upload=lambda file: SimpleNamespace(
                    name="files/chunk-0",
                    state=SimpleNamespace(name="ACTIVE"),
                ),
                delete=lambda name: None,
            )
            self.models = SimpleNamespace(generate_content=self._generate_content)

        @staticmethod
        def _generate_content(**kwargs):
            captured_configs.append(kwargs["config"])
            return SimpleNamespace(
                parsed=None,
                text='{"period_events": [], "time_anchors": [], '
                '"tile_readings": [], "candidate_numbers": [], '
                '"confidence": 0.0, "reasoning": ""}',
            )

    monkeypatch.setattr("google.genai.Client", RecordingClient)

    pass1 = GeminiPass1Analyzer(api_key="test-key", timeout_sec=45.0)
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "c0.mp4")
    pass1.analyze_chunk(sample_context, chunk)

    pass2 = GeminiCropGridCapResolver(api_key="test-key", timeout_sec=60.0)
    crop = np.zeros((32, 32, 3), dtype=np.uint8)
    selected = SelectedCrops(
        crops=[CropCandidate(0, 5.0, crop, 100.0)],
        contact_sheet_jpeg=b"jpeg",
        contact_sheet_bgr=crop,
    )
    pass2.resolve(selected, allowed_cap_numbers=[7, 9])

    assert len(captured_client_kwargs) == 2
    assert captured_client_kwargs[0]["http_options"].timeout == 45000  # type: ignore[union-attr]
    assert captured_client_kwargs[1]["http_options"].timeout == 60000  # type: ignore[union-attr]

    assert len(captured_configs) == 2
    for cfg in captured_configs:
        schema_dump = cfg.response_schema.model_dump(exclude_none=True)  # type: ignore[union-attr]
        assert not _contains_key(schema_dump, "default")


def test_pass1_schema_no_longer_asks_gemini_for_is_lead_to_goal() -> None:
    schema = _build_pass1_response_schema(genai_types).model_dump(exclude_none=True)

    assert not _contains_key(schema, "is_lead_to_goal")
    assert "is_lead_to_goal" not in Pass1RawEvent.model_fields


def test_legacy_is_lead_to_goal_in_a_pass1_payload_is_ignored() -> None:
    raw = Pass1RawEvent.model_validate(
        {
            "time_sec": 1.0,
            "prompt_code": "EVT",
            "period_number": 1,
            "is_lead_to_goal": True,
            "confidence": 0.9,
        }
    )

    assert "is_lead_to_goal" not in raw.model_dump()


def test_gemini_pass1_requires_explicit_top_level_keys_in_dict_and_json(
    monkeypatch: pytest.MonkeyPatch,
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("video_analyzer.pass1.gemini_client.time.sleep", lambda _: None)
    chunk = VideoChunk(index=2, start_sec=0.0, end_sec=60.0, path=tmp_path / "c2.mp4")

    for bad_response in (
        SimpleNamespace(parsed={"period_events": []}, text=None),
        SimpleNamespace(parsed={"time_anchors": []}, text=None),
        SimpleNamespace(parsed=None, text='{"period_events": []}'),
        SimpleNamespace(parsed=None, text='{"time_anchors": []}'),
    ):
        analyzer = _build_analyzer_with_response(bad_response)
        with pytest.raises(RuntimeError, match="missing required keys"):
            analyzer.analyze_chunk(sample_context, chunk)

    dict_empty = _build_analyzer_with_response(
        SimpleNamespace(parsed={"period_events": [], "time_anchors": []}, text=None)
    )
    res_dict = dict_empty.analyze_chunk(sample_context, chunk)
    assert res_dict.period_events == []
    assert res_dict.time_anchors == []


def test_gemini_pass1_retries_malformed_json_inside_retry_loop(
    monkeypatch: pytest.MonkeyPatch,
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("video_analyzer.pass1.gemini_client.time.sleep", lambda _: None)
    chunk = VideoChunk(index=1, start_sec=0.0, end_sec=60.0, path=tmp_path / "c1.mp4")

    def build_sequenced_analyzer(responses: list[object]) -> tuple[GeminiPass1Analyzer, list[int]]:
        calls: list[int] = []

        class FakeFiles:
            @staticmethod
            def upload(file: str):
                return SimpleNamespace(name="files/chunk-1", state=SimpleNamespace(name="ACTIVE"))

            @staticmethod
            def delete(name: str):
                return None

        class FakeModels:
            @staticmethod
            def generate_content(**kwargs):
                idx = len(calls)
                calls.append(idx + 1)
                return responses[idx]

        fake_client = SimpleNamespace(files=FakeFiles(), models=FakeModels())
        return GeminiPass1Analyzer(api_key="test-key", client=fake_client), calls

    # Recovers on 3rd attempt when first two return malformed JSON
    recovering_analyzer, recovering_calls = build_sequenced_analyzer(
        [
            SimpleNamespace(parsed=None, text="{not json"),
            SimpleNamespace(parsed=None, text='{"period_events": [}'),
            SimpleNamespace(parsed=None, text='{"period_events": [], "time_anchors": []}'),
        ]
    )
    res = recovering_analyzer.analyze_chunk(sample_context, chunk)
    assert res.period_events == []
    assert res.time_anchors == []
    assert recovering_calls == [1, 2, 3]

    # Exhausts all 3 retries and raises clear RuntimeError when all fail
    failing_analyzer, failing_calls = build_sequenced_analyzer(
        [
            SimpleNamespace(parsed=None, text="{bad-1"),
            SimpleNamespace(parsed=None, text="{bad-2"),
            SimpleNamespace(parsed=None, text="{bad-3"),
        ]
    )
    with pytest.raises(RuntimeError, match="invalid JSON for chunk 1"):
        failing_analyzer.analyze_chunk(sample_context, chunk)
    assert failing_calls == [1, 2, 3]


def test_pass1_prompt_builder_uses_full_unrounded_chunk_duration(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    builder = Pass1PromptBuilder()

    chunk_precise = VideoChunk(index=0, start_sec=0.0, end_sec=10.126, path=tmp_path / "c0.mp4")
    prompt_precise = builder.build_chunk_prompt(sample_context, chunk_precise)
    assert "Clip duration: 10.126s" in prompt_precise
    assert "valid range 0.0 to 10.126)" in prompt_precise
    assert "0.0 to 10.13)" not in prompt_precise

    chunk_sub = VideoChunk(index=1, start_sec=105.1, end_sec=120.3, path=tmp_path / "c1.mp4")
    prompt_sub = builder.build_chunk_prompt(sample_context, chunk_sub)
    assert "Clip duration: 15.2s" in prompt_sub
    assert "valid range 0.0 to 15.2)" in prompt_sub
    # The absolute position is context only (#182): it is stated once, marked as such, and the
    # legacy timeline window section with its competing time scale stays removed.
    assert "Chunk Timeline Window" not in prompt_sub
    assert "105.10s" not in prompt_sub
    assert (
        "this clip covers 105.1s to 120.3s of the full match video. Use it only to place the "
        "clip in the match; `time_sec` stays relative to the clip start."
    ) in prompt_sub


def test_gemini_clients_extract_usage_metadata_from_responses(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=60.0, path=tmp_path / "c0.mp4")
    pass1_usage_meta = SimpleNamespace(
        prompt_token_count=4000,
        candidates_token_count=350,
        thoughts_token_count=150,
        cached_content_token_count=500,
        total_token_count=4500,
    )
    analyzer = _build_analyzer_with_response(
        SimpleNamespace(
            parsed=None,
            text='{"period_events": [], "time_anchors": []}',
            usage_metadata=pass1_usage_meta,
        )
    )
    pass1_res = analyzer.analyze_chunk(sample_context, chunk)
    assert pass1_res.token_usage is not None
    assert pass1_res.token_usage.call_count == 1
    assert pass1_res.token_usage.prompt_tokens == 4000
    assert pass1_res.token_usage.candidates_tokens == 350
    assert pass1_res.token_usage.thoughts_tokens == 150
    assert pass1_res.token_usage.cached_content_tokens == 500
    assert pass1_res.token_usage.total_tokens == 4500

    pass2_usage_meta = SimpleNamespace(
        prompt_token_count=800,
        candidates_token_count=90,
        thoughts_token_count=30,
        cached_content_token_count=0,
        total_token_count=920,
    )
    fake_pass2_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                parsed=None,
                text=(
                    '{"tile_readings": [{"tile_index": 1, "cap_number": 7, "confidence": 0.95}], '
                    '"consensus_cap_number": 7, "confidence": 0.95, '
                    '"candidate_numbers": [{"cap_number": 7, "score": 0.95}], '
                    '"reasoning": "Clear cap #7"}'
                ),
                usage_metadata=pass2_usage_meta,
            )
        )
    )
    resolver = GeminiCropGridCapResolver(api_key="test-key", client=fake_pass2_client)
    crop = np.zeros((32, 32, 3), dtype=np.uint8)
    selected = SelectedCrops(
        crops=[CropCandidate(0, 5.0, crop, 100.0)],
        contact_sheet_jpeg=b"jpeg",
        contact_sheet_bgr=crop,
    )
    cap_res = resolver.resolve(selected, allowed_cap_numbers=[7, 9])
    assert cap_res.resolved_cap_number == 7
    assert cap_res.token_usage is not None
    assert cap_res.token_usage.call_count == 1
    assert cap_res.token_usage.prompt_tokens == 800
    assert cap_res.token_usage.candidates_tokens == 90
    assert cap_res.token_usage.thoughts_tokens == 30
    assert cap_res.token_usage.total_tokens == 920


def test_gemini_pass1_accumulates_usage_across_retries_without_double_counting(
    monkeypatch: pytest.MonkeyPatch,
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("video_analyzer.pass1.gemini_client.time.sleep", lambda _: None)
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=60.0, path=tmp_path / "c0.mp4")

    responses = [
        SimpleNamespace(
            parsed=None,
            text="{bad json",
            usage_metadata=SimpleNamespace(
                prompt_token_count=1000,
                candidates_token_count=50,
                thoughts_token_count=10,
                cached_content_token_count=None,
                total_token_count=1060,
            ),
        ),
        SimpleNamespace(
            parsed=None,
            text='{"period_events": [], "time_anchors": []}',
            usage_metadata=SimpleNamespace(
                prompt_token_count=1200,
                candidates_token_count=80,
                thoughts_token_count=20,
                cached_content_token_count=None,
                total_token_count=1300,
            ),
        ),
    ]
    call_idx = 0

    class FakeClient:
        files = SimpleNamespace(
            upload=lambda file: SimpleNamespace(
                name="files/chunk-0",
                state=SimpleNamespace(name="ACTIVE"),
            ),
            delete=lambda name: None,
        )

        @staticmethod
        def _generate_content(**kwargs):
            nonlocal call_idx
            resp = responses[call_idx]
            call_idx += 1
            return resp

        models = SimpleNamespace(generate_content=_generate_content)

    analyzer = GeminiPass1Analyzer(api_key="test-key", client=FakeClient())
    res = analyzer.analyze_chunk(sample_context, chunk)
    assert res.token_usage is not None
    assert res.token_usage.call_count == 2
    assert res.token_usage.prompt_tokens == 2200
    assert res.token_usage.candidates_tokens == 130
    assert res.token_usage.thoughts_tokens == 30
    assert res.token_usage.total_tokens == 2360


def test_gemini_pass2_cap_resolver_attaches_usage_to_parse_failure_error() -> None:
    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                parsed=None,
                text="{invalid json",
                usage_metadata=SimpleNamespace(
                    prompt_token_count=600,
                    candidates_token_count=40,
                    thoughts_token_count=None,
                    cached_content_token_count=None,
                    total_token_count=640,
                ),
            )
        )
    )
    resolver = GeminiCropGridCapResolver(api_key="test-key", client=fake_client)
    crop = np.zeros((32, 32, 3), dtype=np.uint8)
    selected = SelectedCrops(
        crops=[CropCandidate(0, 5.0, crop, 100.0)],
        contact_sheet_jpeg=b"jpeg",
        contact_sheet_bgr=crop,
    )
    with pytest.raises(CapResolutionError) as exc_info:
        resolver.resolve(selected, allowed_cap_numbers=[7, 9])

    assert exc_info.value.token_usage is not None
    assert exc_info.value.token_usage.call_count == 1
    assert exc_info.value.token_usage.prompt_tokens == 600
    assert exc_info.value.token_usage.candidates_tokens == 40
    assert exc_info.value.token_usage.thoughts_tokens is None
    assert exc_info.value.token_usage.total_tokens == 640


# ---------------------------------------------------------------------------------------------
# Issue #157: thinking control, AFC disabled, resilience wiring
# ---------------------------------------------------------------------------------------------

_EMPTY_PASS1_JSON = '{"period_events": [], "time_anchors": []}'
_CAP_JSON = (
    '{"tile_readings": [], "consensus_cap_number": 7, "confidence": 0.95, '
    '"candidate_numbers": [{"cap_number": 7, "score": 0.95}], "reasoning": "ok"}'
)


class _RecordingGeminiClient:
    """Fake google-genai client recording every generate_content call's config."""

    def __init__(self, text: str, errors: list[Exception] | None = None) -> None:
        self.configs: list[object] = []
        self.generate_calls = 0
        self.upload_calls = 0
        self._text = text
        self._errors = list(errors or [])
        self.files = SimpleNamespace(
            upload=self._upload,
            delete=lambda name: None,
        )
        self.models = SimpleNamespace(generate_content=self._generate_content)

    def _upload(self, file: str):
        self.upload_calls += 1
        return SimpleNamespace(name="files/c", state=SimpleNamespace(name="ACTIVE"))

    def _generate_content(self, **kwargs):
        self.generate_calls += 1
        self.configs.append(kwargs["config"])
        if self._errors:
            raise self._errors.pop(0)
        return SimpleNamespace(parsed=None, text=self._text)


def _selected_crops() -> SelectedCrops:
    crop = np.zeros((32, 32, 3), dtype=np.uint8)
    return SelectedCrops(
        crops=[CropCandidate(0, 5.0, crop, 100.0)],
        contact_sheet_jpeg=b"jpeg",
        contact_sheet_bgr=crop,
    )


def _api_error(code: int, status: str, quota_id: str = "") -> Exception:
    details = [{"violations": [{"quotaId": quota_id}]}] if quota_id else []
    body = {"error": {"code": code, "message": status, "status": status, "details": details}}
    cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return cls(code, body)


def _fast_resilience(slot: str = "pass1") -> GeminiResilience:
    return GeminiResilience(slot, "model", sleep=lambda _: None, rng=lambda: 0.0)


def _chunk(tmp_path: Path) -> VideoChunk:
    return VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "c0.mp4")


def test_unset_thinking_level_omits_thinking_config_but_still_disables_afc(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    pass1_client = _RecordingGeminiClient(_EMPTY_PASS1_JSON)
    GeminiPass1Analyzer(api_key="k", client=pass1_client).analyze_chunk(
        sample_context, _chunk(tmp_path)
    )

    pass2_client = _RecordingGeminiClient(_CAP_JSON)
    GeminiCropGridCapResolver(api_key="k", client=pass2_client).resolve(
        _selected_crops(), allowed_cap_numbers=[7]
    )

    configs = [*pass1_client.configs, *pass2_client.configs]
    assert len(configs) == 2
    for config in configs:
        assert config.thinking_config is None
        assert config.automatic_function_calling.disable is True


def test_configured_thinking_level_sends_only_thinking_level(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    pass1_client = _RecordingGeminiClient(_EMPTY_PASS1_JSON)
    GeminiPass1Analyzer(api_key="k", client=pass1_client, thinking_level="LOW").analyze_chunk(
        sample_context, _chunk(tmp_path)
    )
    pass2_client = _RecordingGeminiClient(_CAP_JSON)
    GeminiCropGridCapResolver(api_key="k", client=pass2_client, thinking_level="minimal").resolve(
        _selected_crops(), allowed_cap_numbers=[7]
    )

    pass1_cfg, pass2_cfg = pass1_client.configs[0], pass2_client.configs[0]
    assert pass1_cfg.thinking_config.thinking_level == genai_types.ThinkingLevel.LOW
    assert pass2_cfg.thinking_config.thinking_level == genai_types.ThinkingLevel.MINIMAL
    for config in (pass1_cfg, pass2_cfg):
        assert config.thinking_config.thinking_budget is None
        assert config.thinking_config.include_thoughts is None
        assert config.automatic_function_calling.disable is True


def test_factories_wire_per_slot_models_thinking_levels_and_resilience() -> None:
    settings = Settings(
        _env_file=None,
        gemini_pass1_thinking_level="MEDIUM",
        gemini_pass2_thinking_level=None,
        gemini_pass1_rpm=30,
        gemini_pass2_rpm=90,
        roboflow_api_key="rf",
        gemini_api_key="g",
    )
    resolver = CapResolverFactory.create(settings)
    assert isinstance(resolver, GeminiCropGridCapResolver)
    assert resolver._model_name == "gemini-3.8-flash"
    assert resolver._thinking_level is None
    assert resolver._resilience.slot == "pass2"

    orchestrator = build_default_orchestrator(settings)
    pass1 = orchestrator._pass1
    assert isinstance(pass1, GeminiPass1Analyzer)
    assert pass1._model_name == "gemini-4-hydrogen"
    assert pass1._thinking_level == "MEDIUM"
    assert pass1._resilience.slot == "pass1"
    assert pass1._resilience._pacer._interval_sec == pytest.approx(2.0)


def test_pass1_transient_errors_are_retried_by_resilience_and_succeed(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    client = _RecordingGeminiClient(
        _EMPTY_PASS1_JSON, errors=[_api_error(503, "UNAVAILABLE"), _api_error(504, "TIMEOUT")]
    )
    analyzer = GeminiPass1Analyzer(api_key="k", client=client, resilience=_fast_resilience())

    result = analyzer.analyze_chunk(sample_context, _chunk(tmp_path))
    assert result.period_events == []
    assert client.generate_calls == 3


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (_api_error(400, "INVALID_ARGUMENT"), BreakerReason.API_ERROR),
        (
            _api_error(429, "RESOURCE_EXHAUSTED", "GenerateRequestsPerDayPerModel-FreeTier"),
            BreakerReason.QUOTA_EXHAUSTED,
        ),
    ],
)
def test_pass1_non_retryable_error_is_not_retried_and_blocks_later_chunks(
    sample_context: AnalysisContext,
    tmp_path: Path,
    error: Exception,
    reason: BreakerReason,
) -> None:
    client = _RecordingGeminiClient(_EMPTY_PASS1_JSON, errors=[error])
    analyzer = GeminiPass1Analyzer(api_key="k", client=client, resilience=_fast_resilience())
    chunk = _chunk(tmp_path)

    with job_scope(GeminiJobScope()):
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            analyzer.analyze_chunk(sample_context, chunk)
        assert exc_info.value.reason is reason
        assert client.generate_calls == 1, "the previous 3-attempt blanket retry is gone"

        uploads_before = client.upload_calls
        with pytest.raises(GeminiCallBlockedError):
            analyzer.analyze_chunk(sample_context, chunk)
        assert client.generate_calls == 1
        assert client.upload_calls == uploads_before, "an open breaker also stops file uploads"


def test_pass2_resolver_uses_resilience_and_stops_calling_when_breaker_is_open() -> None:
    client = _RecordingGeminiClient(
        _CAP_JSON, errors=[_api_error(429, "RESOURCE_EXHAUSTED", "RequestsPerDay")]
    )
    resolver = GeminiCropGridCapResolver(
        api_key="k", client=client, resilience=_fast_resilience("pass2")
    )
    first_crops = _selected_crops()
    second_crops = _selected_crops()
    with job_scope(GeminiJobScope()):
        with pytest.raises(GeminiCallBlockedError) as first:
            resolver.resolve(first_crops, allowed_cap_numbers=[7])
        assert first.value.reason is BreakerReason.QUOTA_EXHAUSTED
        with pytest.raises(GeminiCallBlockedError):
            resolver.resolve(second_crops, allowed_cap_numbers=[7])
    assert client.generate_calls == 1


@pytest.mark.parametrize("code", [403, 503])
def test_pass2_resolver_errors_never_contain_the_api_key(
    code: int, caplog: pytest.LogCaptureFixture
) -> None:
    key = "TopSecretKey-0123456789"
    # This is how Google reports a suspended key.
    error = _api_error(code, f"Consumer 'api_key:{key}' has been suspended.")
    resolver = GeminiCropGridCapResolver(
        api_key=key,
        client=_RecordingGeminiClient(_CAP_JSON, errors=[error] * 10),
        resilience=_fast_resilience("pass2"),
    )
    crops = _selected_crops()

    with (
        caplog.at_level(logging.DEBUG, logger="video_analyzer"),
        job_scope(GeminiJobScope()),
        pytest.raises((GeminiCallBlockedError, GeminiRetriesExhaustedError)) as caught,
    ):
        resolver.resolve(crops, allowed_cap_numbers=[7])

    for text in (caplog.text, str(caught.value)):
        assert "api_key:[REDACTED]" in text
        assert key not in text


class _LabelRecordingResilience(GeminiResilience):
    """Real resilience layer that also records the operation label of every call."""

    def __init__(self, slot: str) -> None:
        super().__init__(slot, "m", max_retries=0, sleep=lambda _: None)
        self.labels: list[str] = []

    def call(self, fn, *, label: str = "<not passed>", **kwargs):
        self.labels.append(label)
        return super().call(fn, label=label, **kwargs)


def test_call_sites_label_files_upload_and_generate_content_operations(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    pass1_resilience = _LabelRecordingResilience("pass1")
    GeminiPass1Analyzer(
        api_key="k", client=_RecordingGeminiClient(_EMPTY_PASS1_JSON), resilience=pass1_resilience
    ).analyze_chunk(sample_context, _chunk(tmp_path))
    pass2_resilience = _LabelRecordingResilience("pass2")
    GeminiCropGridCapResolver(
        api_key="k", client=_RecordingGeminiClient(_CAP_JSON), resilience=pass2_resilience
    ).resolve(_selected_crops(), allowed_cap_numbers=[7])

    assert pass1_resilience.labels == ["files.upload", "generate_content"]
    assert pass2_resilience.labels == ["generate_content"]


def test_gemini_calls_count_against_the_per_job_call_budget(
    sample_context: AnalysisContext,
    tmp_path: Path,
) -> None:
    client = _RecordingGeminiClient(_EMPTY_PASS1_JSON)
    analyzer = GeminiPass1Analyzer(api_key="k", client=client, resilience=_fast_resilience())
    chunk = _chunk(tmp_path)
    with job_scope(GeminiJobScope(max_calls=2)):
        analyzer.analyze_chunk(sample_context, chunk)
        analyzer.analyze_chunk(sample_context, chunk)
        with pytest.raises(GeminiCallBlockedError) as exc_info:
            analyzer.analyze_chunk(sample_context, chunk)
    assert exc_info.value.reason is BreakerReason.BUDGET_EXCEEDED
    assert client.generate_calls == 2


# ------------------------------------------------------------------ Pass 1 sampling rate (#265)

_FILE_URI = "https://generativelanguage.googleapis.com/v1beta/files/c0"


class _SamplingClient:
    """Fake google-genai client whose upload has the given attributes; records the contents."""

    def __init__(self, **file_attributes: object) -> None:
        self.contents: list[list[object]] = []
        self.uploaded = SimpleNamespace(
            name="files/c0", state=SimpleNamespace(name="ACTIVE"), **file_attributes
        )
        self.files = SimpleNamespace(upload=lambda file: self.uploaded, delete=lambda name: None)
        self.models = SimpleNamespace(generate_content=self._generate_content)

    def _generate_content(self, **kwargs):
        self.contents.append(kwargs["contents"])
        return SimpleNamespace(parsed=None, text=_EMPTY_PASS1_JSON)


def _sampled_content(
    client: _SamplingClient,
    context: AnalysisContext,
    tmp_path: Path,
    *,
    chunk_fps: float | None,
    sample_fps: float | None = None,
) -> object:
    """Run one chunk and return the video content sent in front of the prompt."""
    analyzer = GeminiPass1Analyzer(
        api_key="k", client=client, resilience=_fast_resilience(), sample_fps=sample_fps
    )
    chunk = VideoChunk(
        index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "c0.mp4", fps=chunk_fps
    )

    analyzer.analyze_chunk(context, chunk)

    video_content, prompt = client.contents[0]
    assert isinstance(prompt, str)
    return video_content


@pytest.mark.parametrize(
    ("chunk_fps", "sample_fps", "expected_fps"),
    [(4.0, None, 4.0), (None, 4.0, 4.0), (2.0, 4.0, 2.0)],
    ids=["chunk rate", "analyzer fallback", "chunk rate wins"],
)
def test_pass1_sends_the_uploaded_file_as_a_part_with_the_sampling_rate(
    sample_context: AnalysisContext,
    tmp_path: Path,
    chunk_fps: float | None,
    sample_fps: float | None,
    expected_fps: float,
) -> None:
    client = _SamplingClient(uri=_FILE_URI, mime_type="video/quicktime")

    part = _sampled_content(
        client, sample_context, tmp_path, chunk_fps=chunk_fps, sample_fps=sample_fps
    )

    assert isinstance(part, genai_types.Part)
    assert part.file_data is not None
    assert part.file_data.file_uri == _FILE_URI
    assert part.file_data.mime_type == "video/quicktime"
    assert part.video_metadata == genai_types.VideoMetadata(fps=expected_fps)


def test_pass1_defaults_to_mp4_when_the_upload_reports_no_mime_type(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    part = _sampled_content(
        _SamplingClient(uri=_FILE_URI, mime_type=None), sample_context, tmp_path, chunk_fps=4.0
    )

    assert isinstance(part, genai_types.Part)
    assert part.file_data is not None
    assert part.file_data.mime_type == "video/mp4"


@pytest.mark.parametrize("attributes", [{}, {"uri": None}, {"uri": "  "}])
def test_pass1_falls_back_to_the_uploaded_file_with_a_warning_without_a_uri(
    sample_context: AnalysisContext,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    attributes: dict[str, object],
) -> None:
    client = _SamplingClient(**attributes)

    with caplog.at_level("WARNING", logger="video_analyzer.pass1.gemini_client"):
        content = _sampled_content(client, sample_context, tmp_path, chunk_fps=4.0)

    assert content is client.uploaded
    assert "has no URI" in caplog.text


@pytest.mark.parametrize("fps", [None, 0.0, -1.0])
def test_video_content_without_a_positive_rate_is_the_uploaded_file(
    caplog: pytest.LogCaptureFixture, fps: float | None
) -> None:
    uploaded = SimpleNamespace(name="files/c0", uri=_FILE_URI, mime_type="video/mp4")

    with caplog.at_level("WARNING", logger="video_analyzer.pass1.gemini_client"):
        content = _build_video_content(genai_types, uploaded, fps)

    assert content is uploaded
    assert caplog.text == ""
