"""Reads a paper protocol image with Gemini Vision and validates the result deterministically."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from video_analyzer.config import DEFAULT_GEMINI_MODEL, Settings, parse_gemini_model_pricing
from video_analyzer.gemini.request_config import build_generate_content_config
from video_analyzer.gemini.resilience import (
    GENERATE_CONTENT_LABEL,
    PROTOCOL_SLOT,
    BreakerReason,
    GeminiCallBlockedError,
    GeminiJobScope,
    GeminiResilience,
    GeminiResilienceError,
    job_scope,
)
from video_analyzer.schemas.draft import GeminiStageUsageDiagnostics
from video_analyzer.schemas.request import MatchStudioSnapshot
from video_analyzer.studio.protocol_image import (
    ProtocolImage,
    build_protocol_detail_crops,
    decode_protocol_image,
)
from video_analyzer.studio.protocol_models import (
    ProtocolParseRequest,
    ProtocolParseResponse,
    RawProtocolExtraction,
)
from video_analyzer.studio.protocol_prompt import (
    build_protocol_prompt,
    build_protocol_response_schema,
)
from video_analyzer.studio.protocol_validator import validate_protocol
from video_analyzer.usage import estimate_stage_cost, extract_usage_or_unknown

logger = logging.getLogger(__name__)

_MILLISECONDS_PER_SECOND = 1000.0


class ProtocolParserError(RuntimeError):
    """Base class of parser failures; messages never contain upstream text or credentials."""


class ProtocolParserUnavailableError(ProtocolParserError):
    """Gemini is not configured, out of quota or temporarily unavailable; retrying may help."""


class ProtocolExtractionError(ProtocolParserError):
    """Gemini rejected the request or returned an unusable response."""

    def __init__(self, message: str, usage: GeminiStageUsageDiagnostics | None = None) -> None:
        super().__init__(message)
        self.usage = usage


@dataclass(frozen=True, slots=True)
class ProtocolExtraction:
    """Raw reading of a protocol image and the Gemini usage it cost."""

    protocol: RawProtocolExtraction
    usage: GeminiStageUsageDiagnostics


class BaseProtocolParser(ABC):
    """Parses protocol images; subclasses only supply the vision model call."""

    def parse(self, request: ProtocolParseRequest) -> ProtocolParseResponse:
        """Verify the image, extract the protocol and run every deterministic check.

        Args:
            request: Match snapshot, protocol image and optional home cap color.

        Returns:
            The validated protocol. Mistakes on the sheet are reported in ``validation``.

        Raises:
            ProtocolImageError: The image is unusable; the vision model was not called.
            ProtocolParserUnavailableError: The vision model cannot be reached or used now.
            ProtocolExtractionError: The vision model gave no usable reading.
        """
        snapshot = request.studio_snapshot
        image = decode_protocol_image(request.image_base64, request.image_mime_type)
        extraction = self.extract(image, snapshot)
        protocol = extraction.protocol
        validated = validate_protocol(protocol, snapshot, request.home_cap_color_hint)
        return ProtocolParseResponse(
            match_id=snapshot.match.id,
            header=protocol.header,
            cap_color_mapping=validated.cap_color_mapping,
            score_summary=protocol.score_summary,
            rosters=protocol.rosters,
            events=validated.events,
            validation=validated.report,
            unplaced_roster_hints=validated.unplaced_roster_hints,
            gemini_usage=extraction.usage,
        )

    @abstractmethod
    def extract(self, image: ProtocolImage, snapshot: MatchStudioSnapshot) -> ProtocolExtraction:
        """Read the raw protocol from a verified image.

        Args:
            image: Verified protocol image.
            snapshot: Supplies the number and duration of the periods.

        Raises:
            ProtocolParserUnavailableError: The vision model cannot be reached or used now.
            ProtocolExtractionError: The vision model gave no usable reading.
        """


class GeminiProtocolParser(BaseProtocolParser):
    """Protocol parser sending the image to Gemini Vision with a structured response schema.

    Zoomed crops of a landscape sheet travel in the same request as the full image.

    The RPM pacer is process-wide because the quota is, but every request gets its own circuit
    breaker, so one rejected image never blocks later requests.
    """

    def __init__(
        self,
        api_key: str,
        model_name: str = DEFAULT_GEMINI_MODEL,
        timeout_sec: float = 180.0,
        client: Any = None,
        thinking_level: str | None = None,
        resilience: GeminiResilience | None = None,
        pricing_table: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._secrets = (self._api_key,) if self._api_key else ()
        self._model_name = model_name
        self._timeout_sec = timeout_sec
        self._client = client
        self._thinking_level = thinking_level
        self._resilience = resilience or GeminiResilience(PROTOCOL_SLOT, model_name)
        self._pricing_table = pricing_table or parse_gemini_model_pricing(None)

    def extract(self, image: ProtocolImage, snapshot: MatchStudioSnapshot) -> ProtocolExtraction:
        """Read the raw protocol with one Gemini Vision request.

        Raises:
            ProtocolParserUnavailableError: See :meth:`BaseProtocolParser.extract`.
            ProtocolExtractionError: See :meth:`BaseProtocolParser.extract`.
        """
        response = self._generate(image, snapshot)
        usage = self._price(response)
        try:
            protocol = _parse_response(response)
        except ValueError as exc:
            # Only the error type is logged: validation messages quote names from the sheet.
            logger.warning(
                "Gemini protocol response was unusable (%s); the call used %s tokens.",
                type(exc).__name__,
                usage.usage.total_tokens,
            )
            raise ProtocolExtractionError(
                "Gemini returned an unusable protocol reading.", usage
            ) from exc
        return ProtocolExtraction(protocol=protocol, usage=usage)

    def _generate(self, image: ProtocolImage, snapshot: MatchStudioSnapshot) -> Any:
        """Call Gemini under a request-scoped breaker and translate its failures."""
        if not self._api_key and self._client is None:
            raise ProtocolParserUnavailableError(
                "GEMINI_API_KEY is not configured; the protocol scanner is unavailable."
            )
        try:
            with job_scope(GeminiJobScope()):
                return self._call_model(image, snapshot)
        except GeminiResilienceError as exc:
            raise _translate_resilience_error(exc) from exc
        except Exception as exc:
            logger.warning("Gemini protocol request failed (%s).", type(exc).__name__)
            raise ProtocolExtractionError("The Gemini protocol request failed.") from exc

    def _call_model(self, image: ProtocolImage, snapshot: MatchStudioSnapshot) -> Any:
        from google.genai import types

        client = self._get_client()
        configuration = snapshot.sport_configuration
        prompt = build_protocol_prompt(
            configuration.periods_count, configuration.period_duration_minutes
        )
        image_parts = [
            types.Part.from_bytes(data=item.data, mime_type=item.mime_type)
            for item in (image, *build_protocol_detail_crops(image))
        ]
        config = build_generate_content_config(
            types,
            thinking_level=self._thinking_level,
            response_mime_type="application/json",
            response_schema=build_protocol_response_schema(types),
            temperature=0.0,
        )
        return self._resilience.call(
            lambda: client.models.generate_content(
                model=self._model_name,
                contents=[*image_parts, prompt],
                config=config,
            ),
            label=GENERATE_CONTENT_LABEL,
            redacted_secrets=self._secrets,
        )

    def _get_client(self) -> Any:
        if self._client is None:
            from google import genai
            from google.genai import types

            timeout_ms = max(1, round(self._timeout_sec * _MILLISECONDS_PER_SECOND))
            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
        return self._client

    def _price(self, response: Any) -> GeminiStageUsageDiagnostics:
        usage = extract_usage_or_unknown(response)
        return GeminiStageUsageDiagnostics(
            model=self._model_name,
            usage=usage,
            estimated_cost=estimate_stage_cost(self._model_name, usage, self._pricing_table),
        )


def build_protocol_parser(settings: Settings) -> BaseProtocolParser:
    """Build the production protocol parser from the service settings."""
    return GeminiProtocolParser(
        api_key=settings.gemini_api_key,
        model_name=settings.gemini_protocol_model,
        timeout_sec=settings.gemini_request_timeout_sec,
        thinking_level=settings.gemini_protocol_thinking_level,
        resilience=GeminiResilience.from_settings(settings, PROTOCOL_SLOT),
        pricing_table=settings.resolved_gemini_model_pricing,
    )


def _parse_response(response: Any) -> RawProtocolExtraction:
    """Validate the structured response.

    Raises:
        ValueError: The response is empty or does not match the extraction schema.
    """
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, Mapping):
        return RawProtocolExtraction.model_validate(parsed)
    raw_text = getattr(response, "text", None)
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("empty response")
    return RawProtocolExtraction.model_validate_json(raw_text)


def _translate_resilience_error(exc: GeminiResilienceError) -> ProtocolParserError:
    """Separate a request Gemini rejected from an outage or an exhausted quota."""
    if isinstance(exc, GeminiCallBlockedError):
        if exc.reason is BreakerReason.API_ERROR:
            return ProtocolExtractionError("Gemini rejected the protocol request.")
        return ProtocolParserUnavailableError(f"Gemini is unavailable ({exc.reason.value}).")
    return ProtocolParserUnavailableError("Gemini is temporarily unavailable.")
