"""Protocol image checks, Gemini parser (mocked client), prompt, schema and settings."""

from __future__ import annotations

import base64
import json
import logging
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from PIL import Image

from tests.protocol_support import (
    image_base64,
    image_bytes,
    sheet_payload,
    studio_payload,
)
from video_analyzer.config import Settings
from video_analyzer.gemini.resilience import (
    PROTOCOL_SLOT,
    GeminiResilience,
    shared_pacer,
)
from video_analyzer.studio import protocol_image
from video_analyzer.studio.protocol_image import (
    ProtocolImageError,
    decode_protocol_image,
    verify_protocol_image,
)
from video_analyzer.studio.protocol_models import ProtocolParseRequest, RawProtocolExtraction
from video_analyzer.studio.protocol_parser import (
    GeminiProtocolParser,
    ProtocolExtractionError,
    ProtocolParserUnavailableError,
    build_protocol_parser,
)
from video_analyzer.studio.protocol_prompt import (
    build_protocol_prompt,
    build_protocol_response_schema,
)

MODEL = "gemini-4-hydrogen"
SECRET = "AIza-secret-gemini-key"
_USAGE = SimpleNamespace(
    prompt_token_count=2000,
    candidates_token_count=4000,
    thoughts_token_count=500,
    cached_content_token_count=None,
    total_token_count=6500,
)


class FakeGeminiClient:
    """Fake google-genai client: raises the queued errors, then returns the canned response."""

    def __init__(
        self, response: Any = None, errors: list[Exception] | None = None, usage: Any = _USAGE
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.models = SimpleNamespace(generate_content=self._generate_content)
        text = json.dumps(sheet_payload(), ensure_ascii=False)
        self._response = response or SimpleNamespace(parsed=None, text=text, usage_metadata=usage)
        self._errors = list(errors or [])

    def _generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._errors:
            raise self._errors.pop(0)
        return self._response


def _parser(client: FakeGeminiClient, **kwargs: Any) -> GeminiProtocolParser:
    resilience = GeminiResilience(
        PROTOCOL_SLOT, MODEL, max_retries=2, sleep=lambda _: None, rng=lambda: 0.0
    )
    return GeminiProtocolParser(
        api_key=SECRET, model_name=MODEL, client=client, resilience=resilience, **kwargs
    )


def _request(image_format: str = "JPEG", **overrides: Any) -> ProtocolParseRequest:
    payload = {
        "studioSnapshot": studio_payload(),
        "imageBase64": image_base64(image_format),
        "imageMimeType": f"image/{image_format.lower()}",
    }
    return ProtocolParseRequest.model_validate(payload | overrides)


def _api_error(code: int, status: str) -> Exception:
    body = {"error": {"code": code, "message": f"{status} for key {SECRET}", "status": status}}
    cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return cls(code, body)


# --------------------------------------------------------------------- image


@pytest.mark.parametrize("image_format", ["JPEG", "PNG", "WEBP"])
def test_supported_images_decode_from_raw_base64_and_data_uri(image_format: str) -> None:
    data = image_bytes(image_format)
    mime_type = f"image/{image_format.lower()}"
    encoded = base64.b64encode(data).decode("ascii")

    for text in (encoded, f"data:{mime_type};base64,{encoded}", base64.encodebytes(data).decode()):
        image = decode_protocol_image(text, mime_type)
        assert (image.data, image.mime_type) == (data, mime_type)


def test_phone_mpo_photo_is_accepted_as_jpeg() -> None:
    buffer = BytesIO()
    frames = [Image.new("RGB", (32, 32), color) for color in ("white", "black")]
    frames[0].save(buffer, format="MPO", save_all=True, append_images=frames[1:])

    assert Image.open(BytesIO(buffer.getvalue())).format == "MPO"
    assert verify_protocol_image(buffer.getvalue()).mime_type == "image/jpeg"


def test_image_content_must_match_the_declared_type() -> None:
    with pytest.raises(ProtocolImageError, match="content is image/png, but image/jpeg"):
        decode_protocol_image(image_base64("PNG"), "image/jpeg")


@pytest.mark.parametrize("image_format", ["JPEG", "PNG", "WEBP"])
def test_truncated_image_is_corrupt(image_format: str) -> None:
    data = image_bytes(image_format)

    with pytest.raises(ProtocolImageError, match="corrupt"):
        verify_protocol_image(data[: len(data) // 2])


def test_unusable_image_payloads_are_rejected() -> None:
    gif = BytesIO()
    Image.new("RGB", (8, 8)).save(gif, format="GIF")
    for data in (b"%PDF-1.7 not an image", gif.getvalue()):
        with pytest.raises(ProtocolImageError, match="corrupt or is not a supported image"):
            verify_protocol_image(data)
    with pytest.raises(ProtocolImageError, match="not valid base64"):
        decode_protocol_image("***not base64***", "image/jpeg")
    with pytest.raises(ProtocolImageError, match="empty"):
        decode_protocol_image("data:image/jpeg;base64,", "image/jpeg")


@pytest.mark.parametrize(("spare_bytes", "accepted"), [(0, True), (-1, False)])
def test_image_size_limit_is_inclusive(
    monkeypatch: pytest.MonkeyPatch, spare_bytes: int, accepted: bool
) -> None:
    data = image_bytes()
    monkeypatch.setattr(protocol_image, "MAX_PROTOCOL_IMAGE_BYTES", len(data) + spare_bytes)
    encoded = base64.b64encode(data).decode("ascii")

    if accepted:
        assert decode_protocol_image(encoded, "image/jpeg").data == data
        return
    with pytest.raises(ProtocolImageError, match="exceeds 15 MiB"):
        decode_protocol_image(encoded, "image/jpeg")
    with pytest.raises(ProtocolImageError, match="exceeds 15 MiB"):
        verify_protocol_image(data)


def test_production_size_limit_is_15_mib() -> None:
    assert protocol_image.MAX_PROTOCOL_IMAGE_BYTES == 15 * 1024 * 1024


# --------------------------------------------------------------------- Gemini request


def test_parse_sends_one_structured_vision_request_and_validates_the_result() -> None:
    client = FakeGeminiClient()

    request = _request("PNG")

    response = _parser(client, thinking_level="LOW").parse(request)

    assert response.validation.is_valid is True
    assert response.cap_color_mapping.source == "team_name_match"
    assert len(client.calls) == 1
    call = client.calls[0]
    image_part, prompt = call["contents"]
    assert call["model"] == MODEL
    assert image_part.inline_data.mime_type == "image/png"
    assert image_part.inline_data.data == base64.b64decode(request.image_base64)
    assert prompt == build_protocol_prompt(4, 8)
    config = call["config"]
    assert (config.response_mime_type, config.temperature) == ("application/json", 0.0)
    assert config.response_schema == build_protocol_response_schema(genai_types)
    assert config.thinking_config.thinking_level == genai_types.ThinkingLevel.LOW
    assert config.automatic_function_calling.disable is True


def test_usage_and_cost_include_thinking_tokens() -> None:
    usage = _parser(FakeGeminiClient()).parse(_request()).gemini_usage

    assert (usage.model, usage.usage.call_count, usage.usage.total_tokens) == (MODEL, 1, 6500)
    assert usage.estimated_cost is not None
    # 2000 input tokens at $1.50/1M and 4500 output tokens at $7.50/1M.
    assert usage.estimated_cost.total_cost_usd == pytest.approx(0.003 + 0.03375)


def test_missing_usage_metadata_is_unknown_and_custom_pricing_is_used() -> None:
    unknown = _parser(FakeGeminiClient(usage=None)).parse(_request()).gemini_usage
    assert (unknown.usage.call_count, unknown.usage.total_tokens) == (1, None)
    assert unknown.estimated_cost is not None
    assert unknown.estimated_cost.total_cost_usd is None

    pricing = {MODEL: {"input": 1.0, "output": 0.0}}
    priced = _parser(FakeGeminiClient(), pricing_table=pricing).parse(_request()).gemini_usage
    assert priced.estimated_cost is not None
    assert priced.estimated_cost.total_cost_usd == pytest.approx(0.002)


def test_an_already_parsed_response_is_accepted() -> None:
    response = SimpleNamespace(parsed=sheet_payload(), text=None, usage_metadata=_USAGE)

    assert _parser(FakeGeminiClient(response)).parse(_request()).validation.is_valid is True


def test_unusable_image_never_reaches_gemini() -> None:
    client = FakeGeminiClient()
    parser, request = _parser(client), _request(imageBase64="AAAA")

    with pytest.raises(ProtocolImageError):
        parser.parse(request)

    assert client.calls == []


# --------------------------------------------------------------------- failures


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(parsed=None, text="", usage_metadata=_USAGE),
        SimpleNamespace(parsed=None, text=None, usage_metadata=_USAGE),
        SimpleNamespace(parsed=None, text='{"events": [', usage_metadata=_USAGE),
        SimpleNamespace(parsed={"events": []}, text=None, usage_metadata=_USAGE),
    ],
)
def test_unusable_response_is_an_extraction_error_that_keeps_the_usage(response: Any) -> None:
    parser, request = _parser(FakeGeminiClient(response)), _request()

    with pytest.raises(ProtocolExtractionError, match="unusable protocol reading") as exc_info:
        parser.parse(request)

    assert exc_info.value.usage is not None
    assert exc_info.value.usage.usage.total_tokens == 6500


def test_transient_errors_are_retried_then_reported_as_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="video_analyzer")
    recovering = FakeGeminiClient(errors=[_api_error(503, "UNAVAILABLE")])
    assert _parser(recovering).parse(_request()).validation.is_valid is True
    assert len(recovering.calls) == 2

    failing = FakeGeminiClient(errors=[_api_error(503, "UNAVAILABLE")] * 3)
    parser, request = _parser(failing), _request()
    with pytest.raises(ProtocolParserUnavailableError, match="temporarily unavailable"):
        parser.parse(request)
    assert len(failing.calls) == 3
    # Both the retry warnings and the final error quote the upstream text without the key.
    assert "UNAVAILABLE for key [REDACTED]" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_api_error(400, "INVALID_ARGUMENT"), ProtocolExtractionError),
        (_api_error(403, "PERMISSION_DENIED"), ProtocolExtractionError),
        (_api_error(429, "PerDay quota"), ProtocolParserUnavailableError),
        (RuntimeError(f"boom {SECRET}"), ProtocolExtractionError),
    ],
)
def test_a_failed_request_never_blocks_the_next_one_or_leaks_the_key(
    error: Exception, expected: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeGeminiClient(errors=[error])
    parser, request = _parser(client), _request()
    caplog.set_level(logging.DEBUG, logger="video_analyzer")

    with pytest.raises(expected) as exc_info:
        parser.parse(request)

    assert SECRET not in str(exc_info.value)
    assert caplog.records
    assert not [record for record in caplog.records if SECRET in record.getMessage()]
    # The breaker opened by the failure belonged to that request only.
    assert parser.parse(request).validation.is_valid is True
    assert len(client.calls) == 2


def test_missing_api_key_is_reported_before_any_client_is_built() -> None:
    parser = build_protocol_parser(Settings(_env_file=None, gemini_api_key=""))
    request = _request()

    with pytest.raises(ProtocolParserUnavailableError, match="GEMINI_API_KEY"):
        parser.parse(request)


# --------------------------------------------------------------------- prompt and schema


def _walk(schema: Any) -> list[Any]:
    children = [*(schema.properties or {}).values(), *([schema.items] if schema.items else [])]
    return [schema, *(node for child in children for node in _walk(child))]


def test_response_schema_has_no_defaults_and_matches_the_raw_models() -> None:
    schema = build_protocol_response_schema(genai_types)

    assert all(node.default is None for node in _walk(schema))
    assert set(schema.properties) == set(RawProtocolExtraction.model_fields)
    extraction = RawProtocolExtraction.model_validate(sheet_payload())
    pairs = [
        (schema.properties["header"], extraction.header),
        (schema.properties["rosters"].properties["white"], extraction.rosters.white),
        (
            schema.properties["rosters"].properties["blue"].properties["players"].items,
            extraction.rosters.blue.players[0],
        ),
        (schema.properties["events"].items, extraction.events[0]),
        (schema.properties["score_summary"].properties["blue"], extraction.score_summary.blue),
    ]
    for node, model in pairs:
        assert set(node.properties) == set(type(model).model_fields)
        assert set(node.required) == set(node.properties)


@pytest.mark.parametrize(
    "fragment",
    [
        "ПРОТОКОЛ ГРИ",
        "LEFT table: Білі шапочки = White caps",
        "RIGHT table: Сині шапочки = Blue caps",
        "LEFT block from top to bottom first, then the RIGHT block",
        "////////",
        "cramped rows",
        "ALWAYS White-Blue",
        '"НР" = penalty shot that was not scored',
        '"UNKNOWN" = the cell is blank or illegible',
        "has a dot (•)",
        "РЕЗУЛЬТАТ",
        "second ТАЙМ-АУТ box at the bottom right",
        "CIRCLED_X",
    ],
)
def test_prompt_explains_the_sheet(fragment: str) -> None:
    assert fragment in build_protocol_prompt(4, 8)


def test_prompt_follows_the_sport_configuration() -> None:
    prompt = build_protocol_prompt(3, 7)

    assert "3 regular periods of 7:00 minutes" in prompt
    assert "exactly 3 integers" in prompt
    assert "`period_number` 4" in prompt


# --------------------------------------------------------------------- settings


@pytest.fixture
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GEMINI_PROTOCOL_MODEL", "GEMINI_PROTOCOL_THINKING_LEVEL"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.usefixtures("_clean_env")
def test_protocol_settings_defaults_and_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.gemini_protocol_model == MODEL
    assert defaults.gemini_protocol_thinking_level == "LOW"

    monkeypatch.setenv("GEMINI_PROTOCOL_THINKING_LEVEL", " medium ")
    assert Settings(_env_file=None).gemini_protocol_thinking_level == "MEDIUM"
    monkeypatch.setenv("GEMINI_PROTOCOL_THINKING_LEVEL", "none")
    assert Settings(_env_file=None).gemini_protocol_thinking_level is None


@pytest.mark.usefixtures("_clean_env")
def test_flash_lite_omits_only_an_unset_thinking_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_PROTOCOL_MODEL", "models/Gemini-3.5-Flash-Lite")
    assert Settings(_env_file=None).gemini_protocol_thinking_level is None

    monkeypatch.setenv("GEMINI_PROTOCOL_THINKING_LEVEL", "LOW")
    assert Settings(_env_file=None).gemini_protocol_thinking_level == "LOW"


@pytest.mark.parametrize(
    ("model", "expected_rpm"),
    [
        ("gemini-4-hydrogen", 10),
        # Shares the pacer of Pass 2 and the fast verifier without slowing them down.
        ("models/gemini-3.8-flash", 90),
        ("gemini-4-neon", 10),
    ],
)
def test_protocol_slot_reuses_the_rate_of_its_model(model: str, expected_rpm: int) -> None:
    settings = Settings(
        _env_file=None,
        gemini_protocol_model=model,
        gemini_pass1_rpm=10,
        gemini_verifier_fast_rpm=120,
        gemini_pass2_rpm=90,
    )

    resilience = GeminiResilience.from_settings(settings, PROTOCOL_SLOT)

    assert resilience.model == model
    assert resilience._pacer is shared_pacer(model, expected_rpm)
    assert resilience._pacer._interval_sec == pytest.approx(60.0 / expected_rpm)


@pytest.mark.parametrize(("verifier_enabled", "expected_rpm"), [(True, 10), (False, 90)])
def test_disabled_verifier_never_lowers_the_rate_of_pass2(
    verifier_enabled: bool, expected_rpm: int
) -> None:
    model = "gemini-4-neon"
    settings = Settings(
        _env_file=None,
        verifier_enabled=verifier_enabled,
        gemini_protocol_model=model,
        gemini_verifier_model=model,
        gemini_pass2_model=model,
        gemini_pass1_rpm=10,
        gemini_pass2_rpm=90,
    )
    pass2 = GeminiResilience.from_settings(settings, "pass2")

    protocol = GeminiResilience.from_settings(settings, PROTOCOL_SLOT)

    assert protocol._pacer is pass2._pacer
    assert pass2._pacer._interval_sec == pytest.approx(60.0 / expected_rpm)
