"""Gemini Files API client for Pass 1 global video+audio event detection."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar, get_args

from pydantic import BaseModel, ValidationError

from video_analyzer.config import DEFAULT_GEMINI_MODEL
from video_analyzer.gemini.batch_client import BatchRequest
from video_analyzer.gemini.request_config import build_generate_content_config
from video_analyzer.gemini.resilience import (
    FILES_UPLOAD_LABEL,
    GENERATE_CONTENT_LABEL,
    GeminiResilience,
    GeminiResilienceError,
)
from video_analyzer.logging_utils import redact_secrets
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.chunk_context import Pass1ChunkContext
from video_analyzer.pass1.models import ActingTeam, AttackDirection, GoalSide, Pass1ChunkResult
from video_analyzer.pass1.prompt_builder import Pass1PromptBuilder
from video_analyzer.schemas.draft import GeminiTokenUsage, TimeAnchorType
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.usage import aggregate_token_usage, extract_usage_metadata

logger = logging.getLogger(__name__)
_DEFAULT_VIDEO_MIME_TYPE: str = "video/mp4"


def _build_video_content(types_module: Any, active_file: Any, fps: float | None) -> Any:
    """Wrap an uploaded video in a ``Part`` that makes Gemini sample it at ``fps``.

    A bare uploaded file is sampled at Gemini's own default of 1 fps, which drops most frames of
    a 4 fps chunk.

    Args:
        types_module: The ``google.genai.types`` module.
        active_file: The uploaded file, already ``ACTIVE``.
        fps: Sampling rate to request; ``None`` or a non-positive value keeps Gemini's default.

    Returns:
        A ``Part`` with ``VideoMetadata(fps=fps)``, or ``active_file`` itself when no rate is
        requested or the file has no URI to reference.
    """
    if fps is None or fps <= 0:
        return active_file
    file_uri = getattr(active_file, "uri", None)
    if not isinstance(file_uri, str) or not file_uri.strip():
        logger.warning(
            "Uploaded Gemini file '%s' has no URI; Pass 1 cannot request %.2f fps sampling and "
            "falls back to the Gemini default frame rate.",
            getattr(active_file, "name", None),
            fps,
        )
        return active_file
    mime_type = getattr(active_file, "mime_type", None) or _DEFAULT_VIDEO_MIME_TYPE
    part = types_module.Part.from_uri(file_uri=file_uri, mime_type=mime_type)
    part.video_metadata = types_module.VideoMetadata(fps=fps)
    return part


def _build_pass1_response_schema(types_module: Any) -> Any:
    """Build a default-free Gemini response schema compatible with all google-genai versions."""
    event_schema = types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "time_sec": types_module.Schema(type=types_module.Type.NUMBER),
            "prompt_code": types_module.Schema(type=types_module.Type.STRING),
            "period_number": types_module.Schema(type=types_module.Type.INTEGER),
            "actor_bbox_normalized": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=types_module.Schema(type=types_module.Type.NUMBER),
                nullable=True,
            ),
            "pool_zone_hint": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
            "cap_color_hint": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
            "goal_side": types_module.Schema(
                type=types_module.Type.STRING,
                enum=list(get_args(GoalSide)),
                nullable=True,
            ),
            "acting_team": types_module.Schema(
                type=types_module.Type.STRING,
                enum=list(get_args(ActingTeam)),
            ),
            "confidence": types_module.Schema(type=types_module.Type.NUMBER),
            "evidence": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
        },
        required=["time_sec", "prompt_code", "period_number", "confidence"],
    )
    anchor_schema = types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "time_sec": types_module.Schema(type=types_module.Type.NUMBER),
            "period_number": types_module.Schema(type=types_module.Type.INTEGER),
            "type": types_module.Schema(
                type=types_module.Type.STRING,
                enum=[item.value for item in TimeAnchorType],
            ),
            "confidence": types_module.Schema(type=types_module.Type.NUMBER),
            "evidence": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
            "stoppage_reason": types_module.Schema(
                type=types_module.Type.STRING,
                enum=[reason.value for reason in StoppageReason],
                nullable=True,
            ),
        },
        required=["time_sec", "period_number", "type", "confidence", "stoppage_reason"],
    )
    return types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "tracked_attack_direction": types_module.Schema(
                type=types_module.Type.STRING,
                enum=list(get_args(AttackDirection)),
            ),
            "period_events": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=event_schema,
            ),
            "time_anchors": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=anchor_schema,
            ),
        },
        required=["period_events", "time_anchors"],
    )


@dataclass(frozen=True, slots=True)
class Pass1RequestInfo:
    """Non-secret description of the Pass 1 request for one chunk (for debug artifacts)."""

    model_name: str | None = None
    prompt_sha256: str | None = None


def prompt_sha256(prompt: str) -> str:
    """Return the hex SHA-256 digest of a UTF-8 prompt."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


class BasePass1Analyzer(ABC):
    """Interface for Pass 1 global chunk analyzers (facilitates testing and model swaps)."""

    @abstractmethod
    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        """Analyze one overlapping chunk and return chunk-relative candidate events and anchors."""

    def analyze_chunk_in_context(
        self,
        context: AnalysisContext,
        chunk: VideoChunk,
        chunk_context: Pass1ChunkContext | None,
    ) -> Pass1ChunkResult:
        """Like :meth:`analyze_chunk`, with what earlier chunks revealed about this one (#182).

        The default ignores ``chunk_context``; analyzers that build a prompt override it.
        """
        return self.analyze_chunk(context, chunk)

    def describe_request(
        self,
        context: AnalysisContext,
        chunk: VideoChunk,
        chunk_context: Pass1ChunkContext | None = None,
    ) -> Pass1RequestInfo:
        """Describe the request for ``chunk`` without calling any API.

        Args:
            context: Per-job analysis context.
            chunk: The chunk the request is (or was) made for.
            chunk_context: The chunk context the request was built with.

        Returns:
            The model name and prompt digest; unknown values are ``None``.
        """
        return Pass1RequestInfo()


class GeminiChunkAnalyzer[ResultT: BaseModel](ABC):
    """Shows one video chunk to Gemini (Files API) and parses the structured answer.

    Every API request goes through a shared :class:`GeminiResilience` (RPM pacing, classified
    retries, circuit and budget breakers). Malformed model output is retried separately here.

    Each chunk is sampled at its own frame rate (``VideoChunk.fps``); ``sample_fps`` is the rate
    used for chunks that do not carry one.

    Subclasses supply the prompt and describe the answer: its model, which needs a
    ``token_usage`` field, the keys that must be present, and the response schema.
    """

    _result_model: ClassVar[type[BaseModel]]
    _required_keys: ClassVar[frozenset[str]]

    def __init__(
        self,
        api_key: str,
        model_name: str = DEFAULT_GEMINI_MODEL,
        timeout_sec: float = 180.0,
        client: Any = None,
        thinking_level: str | None = None,
        resilience: GeminiResilience | None = None,
        sample_fps: float | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._secrets = (self._api_key,) if self._api_key else ()
        self._model_name = model_name
        self._timeout_sec = timeout_sec
        self._client = client
        self._thinking_level = thinking_level
        self._resilience = resilience or GeminiResilience("pass1", model_name)
        self._sample_fps = sample_fps

    @abstractmethod
    def _build_response_schema(self, types_module: Any) -> Any:
        """Build the Gemini response schema of the answer."""

    @property
    def model_name(self) -> str:
        """Model that watches the chunks."""
        return self._model_name

    @property
    def resilience(self) -> GeminiResilience:
        """Counts the calls against the budget of the job."""
        return self._resilience

    def batch_request(self, key: str, chunk: VideoChunk, prompt: str) -> BatchRequest:
        """Return the same request as :meth:`_request_chunk_analysis` sends, for a batch job.

        Args:
            key: Key of the answer.
            chunk: Chunk to watch.
            prompt: Question about it.
        """
        from google.genai import types

        return BatchRequest(
            key=key,
            prompt=prompt,
            config=self._content_config(types),
            video=chunk.path,
            fps=self._fps_of(chunk),
        )

    def read_batch_answer(self, response: Any, chunk: VideoChunk) -> ResultT:
        """Parse the response to :meth:`batch_request`.

        Raises:
            RuntimeError: The response is not usable.
        """
        return self._parse_response(response, chunk.index)

    def _fps_of(self, chunk: VideoChunk) -> float | None:
        return chunk.fps if chunk.fps is not None else self._sample_fps

    def _content_config(self, types_module: Any) -> Any:
        return build_generate_content_config(
            types_module,
            thinking_level=self._thinking_level,
            response_mime_type="application/json",
            response_schema=self._build_response_schema(types_module),
            temperature=0.1,
        )

    def _request_chunk_analysis(self, chunk: VideoChunk, prompt: str) -> ResultT:
        """Upload the chunk, ask about it and delete the upload again.

        Raises:
            GeminiResilienceError: A breaker is open or all retries failed.
            RuntimeError: No API key is configured, or the answer stays unusable.
        """
        if not self._api_key and self._client is None:
            raise RuntimeError("GEMINI_API_KEY must be set to run Pass 1 video analysis.")

        from google.genai import types

        client = self._get_client()

        uploaded_file = self._resilience.call(
            lambda: client.files.upload(file=str(chunk.path)),
            paced=False,
            counted=False,
            label=FILES_UPLOAD_LABEL,
            redacted_secrets=self._secrets,
        )
        try:
            active_file = self._wait_until_active(client, uploaded_file)
            return self._generate_with_retry(
                client=client,
                video_content=_build_video_content(types, active_file, self._fps_of(chunk)),
                prompt=prompt,
                config=self._content_config(types),
                chunk_index=chunk.index,
            )
        finally:
            self._safe_delete_file(client, uploaded_file)

    def _get_client(self) -> Any:
        if self._client is None:
            from google import genai
            from google.genai import types

            timeout_ms = max(1, int(round(self._timeout_sec * 1000.0)))
            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
        return self._client

    def _wait_until_active(self, client: Any, uploaded_file: Any) -> Any:
        deadline = time.monotonic() + self._timeout_sec
        current = uploaded_file
        while True:
            state = getattr(current, "state", None)
            state_name = getattr(state, "name", str(state or "")).upper()
            if state_name in ("", "ACTIVE"):
                return current
            if state_name == "FAILED":
                raise RuntimeError(
                    f"Gemini failed processing uploaded video chunk '{uploaded_file.name}'."
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for Gemini file '{uploaded_file.name}' to become ACTIVE."
                )
            time.sleep(1.5)
            current = client.files.get(name=uploaded_file.name)

    def _generate_with_retry(
        self,
        client: Any,
        video_content: Any,
        prompt: str,
        config: Any,
        chunk_index: int,
        max_attempts: int = 3,
    ) -> ResultT:
        last_exc: Exception | None = None
        attempt_usages: list[GeminiTokenUsage] = []
        for attempt in range(1, max_attempts + 1):
            try:
                response = self._resilience.call(
                    lambda: client.models.generate_content(
                        model=self._model_name,
                        contents=[video_content, prompt],
                        config=config,
                    ),
                    label=GENERATE_CONTENT_LABEL,
                    redacted_secrets=self._secrets,
                )
                usage = extract_usage_metadata(response)
                if usage is not None:
                    attempt_usages.append(usage)
                result = self._parse_response(response, chunk_index)
                total_usage = aggregate_token_usage(attempt_usages) if attempt_usages else None
                return result.model_copy(update={"token_usage": total_usage})
            except GeminiResilienceError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt == max_attempts:
                    break
                sleep_sec = self._resilience.backoff_delay(attempt - 1)
                logger.warning(
                    "Gemini Pass 1 call attempt %d/%d failed (%s); retrying in %.1fs.",
                    attempt,
                    max_attempts,
                    redact_secrets(str(exc), self._secrets),
                    sleep_sec,
                )
                time.sleep(sleep_sec)
        assert last_exc is not None
        if isinstance(last_exc, RuntimeError):
            raise last_exc
        raise RuntimeError(
            f"Gemini Pass 1 failed for chunk {chunk_index} after {max_attempts} attempts: "
            f"{last_exc}"
        ) from last_exc

    @classmethod
    def _parse_response(cls, response: Any, chunk_index: int) -> ResultT:
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, cls._result_model):
            return parsed
        if isinstance(parsed, dict):
            return cls._validate_payload_dict(parsed, chunk_index)

        raw_text = getattr(response, "text", None)
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise RuntimeError(f"Gemini Pass 1 returned an empty response for chunk {chunk_index}.")
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Gemini Pass 1 returned invalid JSON for chunk {chunk_index}: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise RuntimeError(
                f"Gemini Pass 1 returned a non-object JSON payload for chunk {chunk_index}."
            )
        return cls._validate_payload_dict(payload, chunk_index)

    @classmethod
    def _validate_payload_dict(cls, payload: dict[str, Any], chunk_index: int) -> ResultT:
        missing_keys = sorted(cls._required_keys - payload.keys())
        if missing_keys:
            raise RuntimeError(
                f"Gemini Pass 1 response for chunk {chunk_index} is missing required keys: "
                f"{', '.join(missing_keys)}."
            )
        try:
            return cls._result_model.model_validate(payload)
        except ValidationError as exc:
            raise RuntimeError(
                f"Gemini Pass 1 response failed schema validation for chunk {chunk_index}: {exc}"
            ) from exc

    def _safe_delete_file(self, client: Any, uploaded_file: Any) -> None:
        name = getattr(uploaded_file, "name", None)
        if not name:
            return
        try:
            client.files.delete(name=name)
        except Exception as exc:
            logger.debug(
                "Failed to delete temporary Gemini file '%s': %s",
                name,
                redact_secrets(str(exc), self._secrets),
            )


class GeminiPass1Analyzer(GeminiChunkAnalyzer[Pass1ChunkResult], BasePass1Analyzer):
    """Pass 1 analyzer using the official google-genai SDK and Gemini Files API."""

    _result_model = Pass1ChunkResult
    _required_keys = frozenset({"period_events", "time_anchors"})

    def __init__(
        self,
        api_key: str,
        model_name: str = DEFAULT_GEMINI_MODEL,
        timeout_sec: float = 180.0,
        prompt_builder: Pass1PromptBuilder | None = None,
        client: Any = None,
        thinking_level: str | None = None,
        resilience: GeminiResilience | None = None,
        sample_fps: float | None = None,
    ) -> None:
        super().__init__(
            api_key, model_name, timeout_sec, client, thinking_level, resilience, sample_fps
        )
        self._prompt_builder = prompt_builder or Pass1PromptBuilder()

    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        return self.analyze_chunk_in_context(context, chunk, None)

    def analyze_chunk_in_context(
        self,
        context: AnalysisContext,
        chunk: VideoChunk,
        chunk_context: Pass1ChunkContext | None,
    ) -> Pass1ChunkResult:
        prompt = self._prompt_builder.build_chunk_prompt(context, chunk, chunk_context)
        return self._request_chunk_analysis(chunk, prompt)

    def describe_request(
        self,
        context: AnalysisContext,
        chunk: VideoChunk,
        chunk_context: Pass1ChunkContext | None = None,
    ) -> Pass1RequestInfo:
        prompt = self._prompt_builder.build_chunk_prompt(context, chunk, chunk_context)
        return Pass1RequestInfo(model_name=self._model_name, prompt_sha256=prompt_sha256(prompt))

    def _build_response_schema(self, types_module: Any) -> Any:
        return _build_pass1_response_schema(types_module)
