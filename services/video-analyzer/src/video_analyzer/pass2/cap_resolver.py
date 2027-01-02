"""Pluggable cap-number recognition strategies (Gemini 4K crop grid + local OCR fallback)."""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from typing import Any, TypedDict

from pydantic import BaseModel, Field

from video_analyzer.config import DEFAULT_GEMINI_PASS2_MODEL, Settings
from video_analyzer.gemini.batch_client import BatchRequest
from video_analyzer.gemini.request_config import build_generate_content_config
from video_analyzer.gemini.resilience import GENERATE_CONTENT_LABEL, GeminiResilience
from video_analyzer.pass2.color_constants import colors_match
from video_analyzer.pass2.crop_selector import SelectedCrops
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.usage import extract_usage_metadata

logger = logging.getLogger(__name__)

DEFAULT_CROP_SUBJECT = "cropped player head/cap frames"
DEFAULT_OCCLUSION_HINT = "blur, occlusion, or a bad viewing angle"


def _build_cap_grid_response_schema(types_module: Any) -> Any:
    """Build a default-free Gemini schema for Pass 2 cap-grid recognition."""
    tile_schema = types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "tile_index": types_module.Schema(type=types_module.Type.INTEGER),
            "cap_number": types_module.Schema(
                type=types_module.Type.INTEGER,
                nullable=True,
            ),
            "confidence": types_module.Schema(type=types_module.Type.NUMBER),
            "cap_color": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
        },
        required=["tile_index", "confidence"],
    )
    cand_schema = types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "cap_number": types_module.Schema(type=types_module.Type.INTEGER),
            "score": types_module.Schema(type=types_module.Type.NUMBER),
        },
        required=["cap_number", "score"],
    )
    return types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "tile_readings": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=tile_schema,
            ),
            "consensus_cap_number": types_module.Schema(
                type=types_module.Type.INTEGER,
                nullable=True,
            ),
            "confidence": types_module.Schema(type=types_module.Type.NUMBER),
            "candidate_numbers": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=cand_schema,
            ),
            "observed_cap_color": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
            "reasoning": types_module.Schema(type=types_module.Type.STRING),
        },
        required=[
            "tile_readings",
            "confidence",
            "candidate_numbers",
            "reasoning",
        ],
    )


class CapResolutionError(RuntimeError):
    """Raised when Pass 2 cap resolution fails after receiving a Gemini response."""

    def __init__(
        self,
        message: str,
        *,
        token_usage: GeminiTokenUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.token_usage = token_usage


class CapResolutionResult(BaseModel):
    """Consensus cap-number reading returned by a CapResolver."""

    resolved_cap_number: int | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    candidate_scores: dict[int, float] = Field(default_factory=dict)
    reasoning: str = ""
    observed_cap_color: str | None = None
    """Cap color the model saw on the tracklet (``None`` when not reported or unsupported)."""
    tile_cap_colors: tuple[str | None, ...] = ()
    """Per-tile cap colors in tile order (``None`` if unreported); empty if unsupported."""
    token_usage: GeminiTokenUsage | None = Field(default=None, exclude=True)
    raw_response: dict[str, Any] | None = Field(default=None, exclude=True)
    """Parsed model response kept for Pass 2 debug artifacts only."""


class _GeminiTileReading(BaseModel):
    tile_index: int
    cap_number: int | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    cap_color: str | None = None


class _GeminiCandidateNumber(BaseModel):
    cap_number: int
    score: float = Field(ge=0.0, le=1.0)


class _GeminiCapGridResponse(BaseModel):
    tile_readings: list[_GeminiTileReading] = Field(default_factory=list)
    consensus_cap_number: int | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    candidate_numbers: list[_GeminiCandidateNumber] = Field(default_factory=list)
    observed_cap_color: str | None = None
    reasoning: str = ""


CapPromptBuilder = Callable[..., str]
"""Builds the contact-sheet prompt; accepts the keyword arguments of ``build_cap_grid_prompt``."""


class CapQuestion(TypedDict):
    """Arguments of :meth:`BaseCapResolver.resolve` besides the crops."""

    allowed_cap_numbers: list[int]
    cap_color_hint: str | None
    crop_subject: str | None
    occlusion_hint: str | None
    opponent_cap_color: str | None
    goalkeeper_cap_color: str | None


# A goalkeeper, because every rule of a prompt applies to one.
_SAMPLE_QUESTION = CapQuestion(
    allowed_cap_numbers=[1],
    cap_color_hint="red",
    crop_subject=None,
    occlusion_hint=None,
    opponent_cap_color="blue",
    goalkeeper_cap_color="red",
)


class BaseCapResolver(ABC):
    """Interface for resolving a player's cap number from selected native-4K crops."""

    def ensure_available(self) -> None:
        """Check that every library the resolver needs is installed, without any paid call.

        Raises:
            RuntimeError: A library is missing.
        """
        return None

    @abstractmethod
    def resolve(
        self,
        selected_crops: SelectedCrops,
        allowed_cap_numbers: list[int],
        cap_color_hint: str | None = None,
        crop_subject: str | None = None,
        occlusion_hint: str | None = None,
        opponent_cap_color: str | None = None,
        goalkeeper_cap_color: str | None = None,
    ) -> CapResolutionResult:
        """Read cap number(s) from crops constrained to the team lineup roster.

        ``cap_color_hint`` is the cap color the actor is expected to wear and
        ``opponent_cap_color`` the opposing team's cap color. ``goalkeeper_cap_color`` is the
        sport's goalkeeper cap color, which may appear solid or as panels on a team-color base.
        ``crop_subject`` and ``occlusion_hint`` are sport-specific prompt wording supplied by
        the sport profile. Resolvers that do not prompt a model may ignore the prompt-only
        arguments.
        """


class GeminiCropGridCapResolver(BaseCapResolver):
    """Default cap resolver sending a native-4K contact sheet to Gemini Vision.

    Requests go through a shared :class:`GeminiResilience` (RPM pacing, classified retries,
    circuit and budget breakers). When a breaker is open, ``resolve`` raises
    ``GeminiCallBlockedError`` without calling the API so callers can fall back or fail fast.
    """

    def __init__(
        self,
        api_key: str,
        model_name: str = DEFAULT_GEMINI_PASS2_MODEL,
        timeout_sec: float = 180.0,
        client: Any = None,
        thinking_level: str | None = None,
        resilience: GeminiResilience | None = None,
        prompt_builder: CapPromptBuilder | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._model_name = model_name
        self._timeout_sec = timeout_sec
        self._client = client
        self._thinking_level = thinking_level
        self._resilience = resilience or GeminiResilience("pass2", model_name)
        # ``None`` keeps the production prompt; the offline benchmark injects alternatives.
        self._prompt_builder: CapPromptBuilder = prompt_builder or build_cap_grid_prompt

    def resolve(
        self,
        selected_crops: SelectedCrops,
        allowed_cap_numbers: list[int],
        cap_color_hint: str | None = None,
        crop_subject: str | None = None,
        occlusion_hint: str | None = None,
        opponent_cap_color: str | None = None,
        goalkeeper_cap_color: str | None = None,
    ) -> CapResolutionResult:
        if not self._api_key and self._client is None:
            raise RuntimeError(
                "GEMINI_API_KEY must be set when CAP_RESOLVER_PROVIDER=gemini_crop_grid."
            )

        from google.genai import types

        client = self._get_client()
        prompt = self.prompt_for(
            CapQuestion(
                allowed_cap_numbers=allowed_cap_numbers,
                cap_color_hint=cap_color_hint,
                crop_subject=crop_subject,
                occlusion_hint=occlusion_hint,
                opponent_cap_color=opponent_cap_color,
                goalkeeper_cap_color=goalkeeper_cap_color,
            )
        )
        image_part = types.Part.from_bytes(
            data=selected_crops.contact_sheet_jpeg,
            mime_type="image/jpeg",
        )
        config = self._content_config(types)
        response = self._resilience.call(
            lambda: client.models.generate_content(
                model=self._model_name,
                contents=[image_part, prompt],
                config=config,
            ),
            label=GENERATE_CONTENT_LABEL,
            redacted_secrets=(self._api_key,),
        )
        usage = extract_usage_metadata(response)
        try:
            result = self.read_batch_answer(response, allowed_cap_numbers)
        except Exception as exc:
            raise CapResolutionError(str(exc), token_usage=usage) from exc
        return result.model_copy(update={"token_usage": usage})

    @property
    def model_name(self) -> str:
        """Model that reads the caps."""
        return self._model_name

    @property
    def thinking_level(self) -> str | None:
        """Thinking level of every request."""
        return self._thinking_level

    @property
    def prompt_identity(self) -> str:
        """Digest that changes with the prompt mode and with the wording of the prompt."""
        return hashlib.sha256(self.prompt_for(_SAMPLE_QUESTION).encode("utf-8")).hexdigest()

    @property
    def resilience(self) -> GeminiResilience:
        """Counts the calls against the budget of the job."""
        return self._resilience

    def batch_request(
        self, key: str, contact_sheet_jpeg: bytes, question: CapQuestion
    ) -> BatchRequest:
        """Return the same request as :meth:`resolve` sends, for a batch job.

        Args:
            key: Key of the answer.
            contact_sheet_jpeg: Crops of one player.
            question: What to read from them.
        """
        from google.genai import types

        return BatchRequest(
            key=key,
            prompt=self.prompt_for(question),
            config=self._content_config(types),
            image_jpeg=contact_sheet_jpeg,
        )

    def read_batch_answer(
        self, response: Any, allowed_cap_numbers: Collection[int]
    ) -> CapResolutionResult:
        """Parse the response to a request.

        Raises:
            RuntimeError: The response is empty.
            ValueError: The response is not an answer.
        """
        parsed = self._parse_cap_grid_response(response)
        return self._to_result(parsed, set(allowed_cap_numbers))

    def prompt_for(self, question: CapQuestion) -> str:
        """Return the text that the model gets together with the crops."""
        return self._prompt_builder(
            allowed_cap_numbers=question["allowed_cap_numbers"],
            expected_cap_color=question["cap_color_hint"],
            opponent_cap_color=question["opponent_cap_color"],
            goalkeeper_cap_color=question["goalkeeper_cap_color"],
            crop_subject=question["crop_subject"],
            occlusion_hint=question["occlusion_hint"],
        )

    def _content_config(self, types_module: Any) -> Any:
        return build_generate_content_config(
            types_module,
            thinking_level=self._thinking_level,
            response_mime_type="application/json",
            response_schema=_build_cap_grid_response_schema(types_module),
            temperature=0.0,
        )

    @staticmethod
    def _parse_cap_grid_response(response: Any) -> _GeminiCapGridResponse:
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, _GeminiCapGridResponse):
            return parsed
        if isinstance(parsed, dict):
            return _GeminiCapGridResponse.model_validate(parsed)
        raw_text = getattr(response, "text", None)
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise RuntimeError("Gemini Pass 2 cap resolver returned an empty response.")
        return _GeminiCapGridResponse.model_validate_json(raw_text)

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

    @staticmethod
    def _to_result(
        parsed: _GeminiCapGridResponse,
        allowed_numbers: set[int],
    ) -> CapResolutionResult:
        scores = _collect_candidate_scores(parsed, allowed_numbers)
        resolved = _confirm_consensus(parsed, allowed_numbers, scores)
        resolved_conf = (
            parsed.confidence if resolved is not None else max(scores.values(), default=0.0)
        )
        return CapResolutionResult(
            resolved_cap_number=resolved,
            confidence=resolved_conf,
            candidate_scores=scores,
            reasoning=parsed.reasoning,
            observed_cap_color=_clean_color(parsed.observed_cap_color),
            tile_cap_colors=tuple(_clean_color(tile.cap_color) for tile in parsed.tile_readings),
            raw_response=parsed.model_dump(),
        )


def cap_result_from_raw_response(
    raw_response: Mapping[str, Any],
    allowed_cap_numbers: Collection[int],
) -> CapResolutionResult:
    """Re-derive a cap reading from a persisted ``ocr.rawResponse`` for a given roster.

    Shared by the offline roster replay (#210): the same parsing and consensus rules as a live
    Gemini response run against ``allowed_cap_numbers``, without any API call.

    Raises:
        pydantic.ValidationError: When ``raw_response`` is not a cap-grid response.
    """
    parsed = _GeminiCapGridResponse.model_validate(raw_response)
    return GeminiCropGridCapResolver._to_result(parsed, set(allowed_cap_numbers))


def raw_response_of(result: CapResolutionResult) -> dict[str, Any]:
    """Return a reading in the form that :func:`cap_result_from_raw_response` understands.

    The local OCR has no response of its own, so its scores take the place of one.
    """
    if result.raw_response is not None:
        return result.raw_response
    return _GeminiCapGridResponse(
        consensus_cap_number=result.resolved_cap_number,
        confidence=result.confidence,
        candidate_numbers=[
            _GeminiCandidateNumber(cap_number=number, score=score)
            for number, score in result.candidate_scores.items()
        ],
        observed_cap_color=result.observed_cap_color,
        reasoning=result.reasoning,
    ).model_dump()


def _clean_color(value: str | None) -> str | None:
    """Strip a model-reported color; blank values become ``None``."""
    cleaned = (value or "").strip()
    return cleaned or None


def build_cap_grid_prompt(
    allowed_cap_numbers: list[int],
    expected_cap_color: str | None = None,
    opponent_cap_color: str | None = None,
    crop_subject: str | None = None,
    occlusion_hint: str | None = None,
    goalkeeper_cap_color: str | None = None,
) -> str:
    """Build the Gemini contact-sheet prompt, including the cap-color verification rule.

    Args:
        allowed_cap_numbers: Roster cap numbers the model may return.
        expected_cap_color: Cap color the actor is expected to wear.
        opponent_cap_color: Cap color of the opposing team.
        goalkeeper_cap_color: Sport goalkeeper cap color. When it is also the expected color,
            the prompt explains that goalkeeper caps may be bi-colored.
        crop_subject: Sport-specific description of the cropped subject.
        occlusion_hint: Sport-specific description of what hides cap numbers.

    Returns:
        The full prompt text.
    """
    allowed_str = ", ".join(str(n) for n in sorted(set(allowed_cap_numbers)))
    subject = crop_subject or DEFAULT_CROP_SUBJECT
    obstruction = occlusion_hint or DEFAULT_OCCLUSION_HINT
    color_lines = _cap_color_lines(expected_cap_color, opponent_cap_color)
    color_lines += _goalkeeper_cap_lines(
        expected_cap_color, opponent_cap_color, goalkeeper_cap_color
    )
    return (
        f"You are inspecting a contact sheet of {subject} "
        "from the SAME player tracklet (#1..#N).\n"
        f"Valid cap numbers on the team lineup roster: [{allowed_str}].\n"
        f"{color_lines}"
        "Rules:\n"
        "1. Inspect each numbered tile carefully and read any clearly visible cap digit(s).\n"
        f"2. NEVER guess if {obstruction} hides the number: set "
        "`consensus_cap_number` to null and lower `confidence`.\n"
        "3. Only return numbers present in the valid lineup roster list above.\n"
        "4. Provide ranked `candidate_numbers` when partially readable.\n"
        "5. Report the cap color of each tile in `cap_color` and the dominant cap color of "
        "the player in `observed_cap_color` (null when unclear).\n"
        "6. If the observed cap color does NOT match the expected cap color, set "
        "`consensus_cap_number` to null."
    )


_STRICT_RULES = (
    "7. STRICT ABSTENTION: prefer null over guessing. If a digit is blurred, partial, cut "
    "off, or seen at a steep angle, set `consensus_cap_number` to null instead of "
    "guessing it.\n"
    "8. Report a digit only when every digit shows clear multi-pixel stroke evidence in at "
    "least one tile; do not infer digits from the roster list or from the overall shape.\n"
    "9. Do NOT confuse similar numbers: check 11 vs 12, 14 vs 4, 6 vs 8 vs 9, and 2 vs 3 "
    "stroke by stroke before answering, and abstain when the strokes are not distinct.\n"
    "10. Lower `confidence` (below 0.5) whenever any digit is uncertain; reserve high "
    "confidence for numbers that are unambiguous in several tiles."
)


def build_strict_cap_grid_prompt(
    allowed_cap_numbers: list[int],
    expected_cap_color: str | None = None,
    opponent_cap_color: str | None = None,
    crop_subject: str | None = None,
    occlusion_hint: str | None = None,
    goalkeeper_cap_color: str | None = None,
) -> str:
    """Build the strict null-abstention variant of the contact-sheet prompt.

    It is the default prompt plus extra rules that push the model to abstain rather than
    misread blurred, partial or angled digits. Used only by the offline benchmark.

    Args:
        allowed_cap_numbers: Roster cap numbers the model may return.
        expected_cap_color: Cap color the actor is expected to wear.
        opponent_cap_color: Cap color of the opposing team.
        crop_subject: Sport-specific description of the cropped subject.
        occlusion_hint: Sport-specific description of what hides cap numbers.
        goalkeeper_cap_color: Sport goalkeeper cap color.

    Returns:
        The full prompt text.
    """
    base = build_cap_grid_prompt(
        allowed_cap_numbers=allowed_cap_numbers,
        expected_cap_color=expected_cap_color,
        opponent_cap_color=opponent_cap_color,
        crop_subject=crop_subject,
        occlusion_hint=occlusion_hint,
        goalkeeper_cap_color=goalkeeper_cap_color,
    )
    return f"{base}\n{_STRICT_RULES}"


def _goalkeeper_cap_lines(
    expected: str | None, opponent: str | None, goalkeeper: str | None
) -> str:
    """Explain bi-colored goalkeeper caps when the expected actor is the goalkeeper."""
    if not (expected and goalkeeper and colors_match(expected, goalkeeper)):
        return ""
    lines = (
        f"Goalkeeper caps may be solid {goalkeeper} or bi-colored ({goalkeeper} panels or "
        "ear-guards on a team-color base). When goalkeeper panels are visible next to the "
        f"tracked team's base color, report `observed_cap_color` as '{goalkeeper}' and do NOT "
        "treat it as a mismatch.\n"
    )
    if opponent:
        lines += (
            f"A {goalkeeper} cap on the opponent's {opponent} base belongs to the opponent "
            "goalkeeper: set `consensus_cap_number` to null and report the base color.\n"
        )
    return lines


def _cap_color_lines(expected: str | None, opponent: str | None) -> str:
    lines = ""
    if expected:
        lines += f"Expected cap color of the acting player: {expected}.\n"
    if opponent:
        lines += f"Opponent team cap color (must NOT be accepted): {opponent}.\n"
    return lines


def _collect_candidate_scores(
    parsed: _GeminiCapGridResponse,
    allowed_numbers: set[int],
) -> dict[int, float]:
    """Merge candidate and tile-reading scores for allowed numbers, keeping the best per cap."""
    scores: dict[int, float] = {}
    for cand in parsed.candidate_numbers:
        if cand.cap_number in allowed_numbers:
            scores[cand.cap_number] = max(scores.get(cand.cap_number, 0.0), cand.score)

    for tile in parsed.tile_readings:
        if tile.cap_number in allowed_numbers:
            scores[tile.cap_number] = max(scores.get(tile.cap_number, 0.0), tile.confidence * 0.9)
    return scores


def _sole_top_candidate(scores: dict[int, float]) -> int | None:
    """Return the cap number holding the unique highest score, or None when tied or empty."""
    top_score = max(scores.values(), default=0.0)
    top_candidates = [num for num, score in scores.items() if score == top_score]
    return top_candidates[0] if len(top_candidates) == 1 else None


def _confirm_consensus(
    parsed: _GeminiCapGridResponse,
    allowed_numbers: set[int],
    scores: dict[int, float],
) -> int | None:
    """Accept the model's consensus cap only if it also stays the unique top-scoring candidate.

    Mutates ``scores`` by folding the consensus confidence into the accepted cap's score.
    """
    consensus = parsed.consensus_cap_number
    if consensus not in allowed_numbers:
        return None
    if scores and _sole_top_candidate(scores) != consensus:
        return None
    scores[consensus] = max(scores.get(consensus, 0.0), parsed.confidence)
    if max(scores.values()) <= 0.0 or _sole_top_candidate(scores) != consensus:
        return None
    return consensus


class LocalOcrCapResolver(BaseCapResolver):
    """Optional local EasyOCR fallback adapter performing multi-frame digit voting."""

    def __init__(self, languages: list[str] | None = None, reader: Any = None) -> None:
        self._languages = languages or ["en"]
        self._reader = reader
        # Guards lazy reader creation only; ``readtext`` stays unsynchronized by design.
        self._reader_lock = threading.Lock()

    def ensure_available(self) -> None:
        """Check that EasyOCR can be imported; its models are only loaded for the first crop.

        Raises:
            RuntimeError: EasyOCR is not installed.
        """
        if self._reader is None:
            _import_easyocr()

    def resolve(
        self,
        selected_crops: SelectedCrops,
        allowed_cap_numbers: list[int],
        cap_color_hint: str | None = None,
        crop_subject: str | None = None,
        occlusion_hint: str | None = None,
        opponent_cap_color: str | None = None,
        goalkeeper_cap_color: str | None = None,
    ) -> CapResolutionResult:
        reader = self._get_reader()
        allowed_set = set(allowed_cap_numbers)
        votes: dict[int, list[float]] = defaultdict(list)

        for crop in selected_crops.crops:
            results = reader.readtext(crop.crop_bgr, allowlist="0123456789")
            crop_best: dict[int, float] = {}
            for _, text, conf in results:
                digits = re.sub(r"\D", "", str(text))
                if not digits:
                    continue
                number = int(digits)
                if number in allowed_set:
                    bounded_conf = max(0.0, min(1.0, float(conf)))
                    crop_best[number] = max(crop_best.get(number, 0.0), bounded_conf)
            for number, best_conf in crop_best.items():
                votes[number].append(best_conf)

        if not votes:
            return CapResolutionResult(
                resolved_cap_number=None,
                confidence=0.0,
                candidate_scores={},
                reasoning="Local OCR found no valid roster digits across crops.",
            )

        total_crops = max(1, len(selected_crops.crops))
        candidate_scores: dict[int, float] = {}
        for num, confs in votes.items():
            mean_conf = sum(confs) / len(confs)
            vote_ratio = min(1.0, len(confs) / total_crops)
            candidate_scores[num] = round(min(1.0, mean_conf * 0.7 + vote_ratio * 0.3), 4)

        best_score = max(candidate_scores.values())
        top_candidates = sorted(
            num for num, score in candidate_scores.items() if score == best_score
        )
        if len(top_candidates) > 1:
            tied_labels = ", ".join(f"#{num}" for num in top_candidates)
            return CapResolutionResult(
                resolved_cap_number=None,
                confidence=best_score,
                candidate_scores=candidate_scores,
                reasoning=(
                    f"Local OCR tied at {best_score:.4f} across caps [{tied_labels}]; "
                    "leaving unresolved for review."
                ),
            )

        best_num = top_candidates[0]
        return CapResolutionResult(
            resolved_cap_number=best_num,
            confidence=best_score,
            candidate_scores=candidate_scores,
            reasoning=(
                f"Local OCR matched cap #{best_num} in {len(votes[best_num])}/{total_crops} crops."
            ),
        )

    def _get_reader(self) -> Any:
        if self._reader is not None:
            return self._reader
        with self._reader_lock:
            if self._reader is None:
                self._reader = self._create_reader()
        return self._reader

    def _create_reader(self) -> Any:
        return _import_easyocr().Reader(self._languages, gpu=False, verbose=False)


def _import_easyocr() -> Any:
    """Return the optional OCR library, or raise :class:`RuntimeError` if it is not installed."""
    try:
        import easyocr
    except ImportError as exc:
        raise RuntimeError(
            "easyocr is required when CAP_RESOLVER_PROVIDER=local_ocr. "
            "Install it with: pip install '.[ocr]'"
        ) from exc
    return easyocr


class CapResolverFactory:
    """Factory creating the configured CapResolver strategy."""

    @staticmethod
    def prompt_builder_for(settings: Settings) -> CapPromptBuilder:
        """Prompt builder selected by ``PASS2_CAP_OCR_PROMPT_MODE`` (#210)."""
        if settings.pass2_cap_ocr_prompt_mode == "default":
            return build_cap_grid_prompt
        return build_strict_cap_grid_prompt

    @staticmethod
    def create(
        settings: Settings,
        resilience: GeminiResilience | None = None,
    ) -> BaseCapResolver:
        provider = settings.cap_resolver_provider.strip().lower()
        if provider == "gemini_crop_grid":
            return GeminiCropGridCapResolver(
                api_key=settings.gemini_api_key,
                model_name=settings.gemini_pass2_model,
                timeout_sec=settings.gemini_request_timeout_sec,
                thinking_level=settings.gemini_pass2_thinking_level,
                resilience=resilience or GeminiResilience.from_settings(settings, "pass2"),
                prompt_builder=CapResolverFactory.prompt_builder_for(settings),
            )
        if provider == "local_ocr":
            return LocalOcrCapResolver(languages=settings.ocr_languages)
        raise ValueError(
            f"Unsupported CAP_RESOLVER_PROVIDER '{settings.cap_resolver_provider}'. "
            "Supported providers: 'gemini_crop_grid', 'local_ocr'."
        )
