"""Asks a fast Gemini model when exactly a short clip shows one row of the protocol."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from video_analyzer.config import Settings, normalize_gemini_model_name
from video_analyzer.gemini.batch_client import BatchRequest
from video_analyzer.gemini.request_config import build_generate_content_config
from video_analyzer.gemini.resilience import GENERATE_CONTENT_LABEL, GeminiResilience
from video_analyzer.logging_utils import redact_secrets
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.usage import extract_usage_or_unknown

# A breaker of its own: trouble with this optional step must not stop Pass 2.
_SLOT = "protocol_refiner"
_MIME_TYPE = "video/mp4"
_MILLISECONDS = 1000.0
# The estimated time is good enough to go on with, so nobody waits long for a better one.
_MAX_TIMEOUT_SEC = 60.0
_MAX_RETRIES = 2


class RowSighting(BaseModel):
    """Answer of the model about one row; the offset counts from the start of the clip."""

    found: bool
    offset_sec: float | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    actor_bbox_normalized: list[float] | None = None
    evidence: str | None = None


class BaseRowLocator(ABC):
    """Finds the moment of a protocol row in a clip."""

    model_name: str

    @abstractmethod
    def locate(
        self, clip: bytes, fps: float, prompt: str, usages: list[GeminiTokenUsage]
    ) -> RowSighting:
        """Return what the model found.

        Args:
            clip: MP4 file with sound.
            fps: Frame rate of the clip, at which the model should watch it.
            prompt: Tells what to look for.
            usages: Receives the tokens of every answer, also of an unusable one.

        Raises:
            GeminiResilienceError: The model cannot be reached.
            RuntimeError: Its answer is unusable.
        """

    def redact(self, text: str) -> str:
        """Remove secrets from an error text."""
        return text


class GeminiRowLocator(BaseRowLocator):
    """Row locator over the Gemini API; the clips are short enough to be sent inline."""

    def __init__(
        self,
        api_key: str,
        model_name: str,
        thinking_level: str | None,
        resilience: GeminiResilience,
        timeout_sec: float = _MAX_TIMEOUT_SEC,
        client: Any = None,
    ) -> None:
        """Create the locator; nothing is called yet.

        Args:
            api_key: Key of the Gemini API.
            model_name: Fast model that watches the clips.
            thinking_level: Thinking level; ``None`` leaves it out for models without one.
            resilience: Pacer, retries and circuit breaker.
            timeout_sec: Longest time to wait for one answer.
            client: Client to use instead of a new one.
        """
        self.model_name = model_name
        self._api_key = api_key.strip()
        self._secrets = (self._api_key,) if self._api_key else ()
        self._thinking_level = thinking_level
        self._resilience = resilience
        self._timeout_sec = timeout_sec
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings, client: Any = None) -> GeminiRowLocator:
        """Build the locator with the fast verifier model, or with the one of Pass 2."""
        model = settings.resolved_protocol_refiner_model
        is_pass2_model = normalize_gemini_model_name(model) == normalize_gemini_model_name(
            settings.gemini_pass2_model
        )
        resilience = GeminiResilience(
            _SLOT,
            model,
            # The strictest rate asked for a model counts, so Pass 2 has to keep its own.
            rpm=settings.gemini_pass2_rpm if is_pass2_model else settings.gemini_verifier_fast_rpm,
            max_retries=min(_MAX_RETRIES, settings.gemini_max_retries),
            retry_base_sec=settings.gemini_retry_base_sec,
            pricing_table=settings.resolved_gemini_model_pricing,
        )
        return cls(
            api_key=settings.gemini_api_key,
            model_name=model,
            thinking_level=settings.resolved_protocol_refiner_thinking_level,
            resilience=resilience,
            timeout_sec=min(_MAX_TIMEOUT_SEC, settings.gemini_request_timeout_sec),
            client=client,
        )

    def redact(self, text: str) -> str:
        """See :meth:`BaseRowLocator.redact`."""
        return redact_secrets(text, self._secrets)

    @property
    def resilience(self) -> GeminiResilience:
        """Counts the calls against the budget of the job."""
        return self._resilience

    @property
    def thinking_level(self) -> str | None:
        """Thinking level of every request."""
        return self._thinking_level

    def batch_request(self, key: str, clip: Path, fps: float, prompt: str) -> BatchRequest:
        """Return the same request as :meth:`locate` sends, for a batch job.

        Args:
            key: Key of the answer.
            clip: MP4 file with sound.
            fps: Frame rate of the clip, at which the model should watch it.
            prompt: Tells what to look for.
        """
        from google.genai import types

        return BatchRequest(key, prompt, self._content_config(types), video=clip, fps=fps)

    def read_batch_answer(self, response: Any) -> RowSighting:
        """Parse the response to :meth:`batch_request`.

        Raises:
            RuntimeError: The response is empty.
            ValueError: The response is not an answer.
        """
        return _parse(response)

    def _content_config(self, types_module: Any) -> Any:
        return build_generate_content_config(
            types_module,
            thinking_level=self._thinking_level,
            response_mime_type="application/json",
            response_schema=build_sighting_schema(types_module),
            temperature=0.0,
        )

    def locate(
        self, clip: bytes, fps: float, prompt: str, usages: list[GeminiTokenUsage]
    ) -> RowSighting:
        """See :meth:`BaseRowLocator.locate`."""
        from google.genai import types

        client = self._get_client(types)
        part = types.Part.from_bytes(data=clip, mime_type=_MIME_TYPE)
        part.video_metadata = types.VideoMetadata(fps=fps)
        config = self._content_config(types)
        response = self._resilience.call(
            lambda: client.models.generate_content(
                model=self.model_name, contents=[part, prompt], config=config
            ),
            label=GENERATE_CONTENT_LABEL,
            redacted_secrets=self._secrets,
        )
        usage = extract_usage_or_unknown(response)
        usages.append(usage.model_copy(update={"model_name": self.model_name}))
        return _parse(response)

    def _get_client(self, types_module: Any) -> Any:
        if self._client is None:
            from google import genai

            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types_module.HttpOptions(
                    timeout=max(1, round(self._timeout_sec * _MILLISECONDS))
                ),
            )
        return self._client


def build_sighting_schema(types_module: Any) -> Any:
    """Build the Gemini response schema of :class:`RowSighting`."""
    kinds = types_module.Type
    number = types_module.Schema(type=kinds.NUMBER)
    return types_module.Schema(
        type=kinds.OBJECT,
        properties={
            "found": types_module.Schema(type=kinds.BOOLEAN),
            "offset_sec": types_module.Schema(type=kinds.NUMBER, nullable=True),
            "confidence": number,
            "actor_bbox_normalized": types_module.Schema(
                type=kinds.ARRAY, items=number, nullable=True
            ),
            "evidence": types_module.Schema(type=kinds.STRING, nullable=True),
        },
        required=["found", "offset_sec", "confidence"],
    )


def _parse(response: Any) -> RowSighting:
    """Return the answer; pydantic's error for a wrong one is a ``ValueError``."""
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, RowSighting):
        return parsed
    if isinstance(parsed, dict):
        return RowSighting.model_validate(parsed)
    text = getattr(response, "text", None)
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("Gemini returned an empty answer.")
    return RowSighting.model_validate_json(text)
