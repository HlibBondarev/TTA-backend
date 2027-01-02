"""Match Studio endpoints (``/v1/studio/...``)."""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Iterator, Mapping
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError
from pydantic.alias_generators import to_camel

from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalyzeRequest,
    StudioReattributeRequest,
)
from video_analyzer.studio.errors import (
    StudioAnalysisUnavailableError,
    StudioCropSheetNotFoundError,
    StudioDraftNotFoundError,
    StudioDraftOutdatedError,
    StudioError,
    StudioLoupeBusyError,
    StudioNoClipsError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioReviewNotReadyError,
    StudioScanBusyError,
    StudioSourceMissingError,
    StudioTimeRangeError,
)
from video_analyzer.studio.loupe import StudioCropRequest
from video_analyzer.studio.media_tokens import StudioMediaToken
from video_analyzer.studio.project_models import (
    StudioProject,
    StudioProjectCreateRequest,
    StudioProjectPatchRequest,
    StudioProjectSummary,
    StudioSegmentMap,
)
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.studio.protocol_image import ProtocolImageError
from video_analyzer.studio.protocol_models import ProtocolParseRequest, ProtocolParseResponse
from video_analyzer.studio.protocol_parser import (
    BaseProtocolParser,
    ProtocolExtractionError,
    ProtocolParserUnavailableError,
)
from video_analyzer.studio.reentry_models import DetectReentryRequest, DetectReentryResponse
from video_analyzer.studio.services import StudioServices

STUDIO_PREFIX = "/v1/studio"
PROTOCOL_PARSE_PATH = "/protocol/parse"
PROJECTS_PATH = "/projects"
PROJECT_PATH = "/projects/{project_id}"
STITCH_PATH = f"{PROJECT_PATH}/stitch"
MEDIA_TOKEN_PATH = f"{PROJECT_PATH}/media-token"
REVIEW_VIDEO_PATH = f"{PROJECT_PATH}/review-video"
NATIVE_CROP_PATH = f"{PROJECT_PATH}/native-crop"
ANALYZE_PATH = f"{PROJECT_PATH}/analyze"
DRAFT_PATH = f"{PROJECT_PATH}/draft"
REATTRIBUTE_PATH = f"{PROJECT_PATH}/reattribute"
DETECT_REENTRY_PATH = f"{PROJECT_PATH}/detect-reentry"
CROP_SHEET_PATH = f"{PROJECT_PATH}/events/{{event_id}}/crop-sheet"

SOURCE_OFFSET_HEADER = "X-Studio-Source-Offset-Sec"
PERIOD_NUMBER_HEADER = "X-Studio-Period-Number"
NATIVE_CROP_RECT_HEADER = "X-Studio-Native-Crop-Rect"
# Response headers that browser code of another origin needs for seeking and for the Loupe.
STUDIO_EXPOSED_HEADERS: tuple[str, ...] = (
    "Content-Range",
    "Accept-Ranges",
    "Content-Length",
    SOURCE_OFFSET_HEADER,
    PERIOD_NUMBER_HEADER,
    NATIVE_CROP_RECT_HEADER,
)

_REPORTED_ERROR_FIELDS = ("type", "loc", "msg")
_VIDEO_MEDIA_TYPE = "video/mp4"
_JPEG_MEDIA_TYPE = "image/jpeg"
# The URL stays the same after a new stitch, so browsers must check whether their copy is current.
_REVALIDATE_HEADERS = {"Cache-Control": "private, no-cache"}
# Any other workspace failure is a 500: an unusable project file or an undecodable frame.
_STATUS_BY_ERROR: dict[type[StudioError], int] = {
    StudioNoClipsError: status.HTTP_400_BAD_REQUEST,
    StudioSourceMissingError: status.HTTP_400_BAD_REQUEST,
    StudioTimeRangeError: status.HTTP_400_BAD_REQUEST,
    StudioProjectNotFoundError: status.HTTP_404_NOT_FOUND,
    StudioReviewNotReadyError: status.HTTP_404_NOT_FOUND,
    StudioDraftNotFoundError: status.HTTP_404_NOT_FOUND,
    StudioCropSheetNotFoundError: status.HTTP_404_NOT_FOUND,
    StudioProjectBusyError: status.HTTP_409_CONFLICT,
    StudioDraftOutdatedError: status.HTTP_409_CONFLICT,
    StudioLoupeBusyError: status.HTTP_503_SERVICE_UNAVAILABLE,
    StudioScanBusyError: status.HTTP_503_SERVICE_UNAVAILABLE,
    StudioAnalysisUnavailableError: status.HTTP_503_SERVICE_UNAVAILABLE,
}

_Responses = dict[int | str, dict[str, Any]]
_NOT_FOUND: _Responses = {status.HTTP_404_NOT_FOUND: {"description": "Unknown project."}}
_STORAGE_FAILED: _Responses = {
    status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The project file is not usable."}
}
_STITCHING: _Responses = {
    status.HTTP_409_CONFLICT: {"description": "The project is being stitched or is in use."}
}
_NO_DRAFT: _Responses = {
    status.HTTP_404_NOT_FOUND: {"description": "Unknown project, or it has no draft yet."}
}
_MEDIA_UNAUTHORIZED: _Responses = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Neither the API key nor a valid token."}
}


class _CompactValidationRoute(APIRoute):
    """Route whose 422 responses do not echo the request body.

    FastAPI repeats the invalid input in every validation error. Here that input can be the whole
    body, including a base64 image of up to 20 MB.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def compact_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(
                    status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                    detail=[
                        {field: error[field] for field in _REPORTED_ERROR_FIELDS}
                        for error in exc.errors()
                    ],
                ) from exc

        return compact_handler


def build_studio_router(protocol_parser: BaseProtocolParser) -> APIRouter:
    """Build the Match Studio router; the caller attaches the API key dependency.

    Args:
        protocol_parser: Parser serving ``POST /v1/studio/protocol/parse``.
    """
    router = APIRouter(prefix=STUDIO_PREFIX, tags=["studio"], route_class=_CompactValidationRoute)

    @router.post(
        PROTOCOL_PARSE_PATH,
        responses={
            status.HTTP_400_BAD_REQUEST: {"description": "Unusable protocol image."},
            status.HTTP_502_BAD_GATEWAY: {"description": "No usable reading from Gemini."},
            status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Gemini is unavailable."},
        },
    )
    def parse_protocol(request: ProtocolParseRequest) -> ProtocolParseResponse:
        """Read and validate one paper protocol image.

        Mistakes on the sheet never fail the request; they are listed in ``validation``.
        """
        try:
            return protocol_parser.parse(request)
        except ProtocolImageError as exc:
            raise _http_error(status.HTTP_400_BAD_REQUEST, exc) from exc
        except ProtocolExtractionError as exc:
            raise _http_error(status.HTTP_502_BAD_GATEWAY, exc) from exc
        except ProtocolParserUnavailableError as exc:
            raise _http_error(status.HTTP_503_SERVICE_UNAVAILABLE, exc) from exc

    return router


def build_studio_project_router(services: StudioServices) -> APIRouter:
    """Build the project, stitch and media token endpoints; they need the API key dependency.

    Args:
        services: The Match Studio workspace.
    """
    router = APIRouter(prefix=STUDIO_PREFIX, tags=["studio"], route_class=_CompactValidationRoute)
    store, stitch_manager = services.store, services.stitch_manager

    @router.post(PROJECTS_PATH, status_code=status.HTTP_201_CREATED, responses={**_STORAGE_FAILED})
    def create_project(request: StudioProjectCreateRequest) -> StudioProject:
        """Create a project from a studio snapshot and, optionally, clips and a protocol."""
        with _studio_errors():
            return store.create(request)

    @router.get(PROJECTS_PATH)
    def list_projects() -> list[StudioProjectSummary]:
        """List the saved projects, the most recently updated first."""
        return store.list_summaries()

    @router.get(PROJECT_PATH, responses={**_NOT_FOUND, **_STORAGE_FAILED})
    def get_project(project_id: UUID) -> StudioProject:
        """Return a project with its stitch state and segment map."""
        with _studio_errors():
            return store.get(project_id)

    @router.patch(PROJECT_PATH, responses={**_NOT_FOUND, **_STITCHING, **_STORAGE_FAILED})
    def patch_project(project_id: UUID, request: StudioProjectPatchRequest) -> StudioProject:
        """Update the fields present in the request; the merged project is validated."""
        with _studio_errors():
            return store.patch(project_id, request)

    @router.delete(
        PROJECT_PATH,
        status_code=status.HTTP_204_NO_CONTENT,
        responses={
            **_NOT_FOUND,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "The project is stitched, analysed or in use, or its folder has other files."
                )
            },
        },
    )
    def delete_project(project_id: UUID) -> None:
        """Delete a project, its review video and its draft; the source clips stay."""
        with _studio_errors():
            store.delete(project_id)

    @router.post(
        STITCH_PATH,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            status.HTTP_400_BAD_REQUEST: {"description": "No clips or a missing source file."},
            **_NOT_FOUND,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "The project is stitched or analysed, or a source clip is in a temp folder."
                )
            },
            **_STORAGE_FAILED,
        },
    )
    def start_stitch(project_id: UUID) -> StudioProject:
        """Queue stitching the period clips; progress is reported in ``stitchState``."""
        with _studio_errors():
            return stitch_manager.start(project_id)

    @router.delete(
        STITCH_PATH,
        status_code=status.HTTP_204_NO_CONTENT,
        responses={
            **_NOT_FOUND,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "Another process stitches the project, or the stitch is stopping or was just "
                    "completed."
                )
            },
            **_STORAGE_FAILED,
        },
    )
    def cancel_stitch(project_id: UUID) -> None:
        """Cancel the stitch of a project; does nothing when none is active."""
        with _studio_errors():
            stitch_manager.cancel(project_id)

    @router.post(MEDIA_TOKEN_PATH, responses={**_NOT_FOUND, **_STORAGE_FAILED})
    def create_media_token(project_id: UUID) -> StudioMediaToken:
        """Mint a token for the ``token`` parameter of the video and image URLs."""
        with _studio_errors():
            store.get(project_id)
        return services.media_tokens.mint(project_id)

    return router


def build_studio_analysis_router(services: StudioServices) -> APIRouter:
    """Build the analysis, draft, re-attribution and scan endpoints; they need the API key.

    Args:
        services: The Match Studio workspace.
    """
    router = APIRouter(prefix=STUDIO_PREFIX, tags=["studio"], route_class=_CompactValidationRoute)
    manager = services.analysis_manager

    @router.post(
        ANALYZE_PATH,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            **_NOT_FOUND,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "No review video yet, the project is stitched, analysed or re-attributed, or "
                    "a source clip is in a temp folder."
                )
            },
            **_STORAGE_FAILED,
            status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "An API key is not configured."},
        },
    )
    def start_analysis(
        project_id: UUID, request: StudioAnalyzeRequest | None = None
    ) -> StudioProject:
        """Queue the dual-team analysis; progress is reported in ``analysisState``."""
        with _studio_errors({StudioReviewNotReadyError: status.HTTP_409_CONFLICT}):
            return manager.start(project_id, request or StudioAnalyzeRequest())

    @router.delete(
        ANALYZE_PATH,
        status_code=status.HTTP_204_NO_CONTENT,
        responses={
            **_NOT_FOUND,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "Another process runs the analysis, or it is still stopping or was just "
                    "completed."
                )
            },
            **_STORAGE_FAILED,
        },
    )
    def cancel_analysis(project_id: UUID) -> None:
        """Cancel the analysis of a project; does nothing when none is active."""
        with _studio_errors():
            manager.cancel(project_id)

    @router.get(DRAFT_PATH, responses={**_NO_DRAFT, **_STORAGE_FAILED})
    def get_draft(project_id: UUID) -> StudioAnalysisDraft:
        """Return the draft of the last successful analysis."""
        with _studio_errors():
            return services.analyses.draft(project_id)

    @router.post(
        REATTRIBUTE_PATH,
        responses={
            **_NO_DRAFT,
            status.HTTP_409_CONFLICT: {
                "description": (
                    "The project is being analysed, its draft or its players were changed "
                    "meanwhile, or the draft does not fit it."
                )
            },
            **_STORAGE_FAILED,
        },
    )
    def reattribute(
        project_id: UUID, request: StudioReattributeRequest | None = None
    ) -> StudioAnalysisDraft:
        """Save new players in the water, if given, and attribute the draft again.

        This needs no video. Only ``rescanUnresolvedCrops`` calls the cap resolver.
        """
        with _studio_errors():
            return manager.reattribute(project_id, request or StudioReattributeRequest())

    @router.post(
        DETECT_REENTRY_PATH,
        responses={
            **_NOT_FOUND,
            status.HTTP_409_CONFLICT: {
                "description": "No review video yet, or the project is being stitched."
            },
            status.HTTP_500_INTERNAL_SERVER_ERROR: {
                "description": "The project file or the review video is not usable."
            },
            status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Another scan is running."},
        },
    )
    def detect_reentry(project_id: UUID, request: DetectReentryRequest) -> DetectReentryResponse:
        """List the moments at which a re-entry zone gets busy; this calls no paid model.

        The answer comes when the whole review video has been scanned.
        """
        with _studio_errors({StudioReviewNotReadyError: status.HTTP_409_CONFLICT}):
            return services.reentry_detector.detect(project_id, request)

    return router


def build_studio_media_router(services: StudioServices) -> APIRouter:
    """Build the endpoints for ``<video>`` and ``<img>``; they need the media access dependency.

    Args:
        services: The Match Studio workspace.
    """
    router = APIRouter(prefix=STUDIO_PREFIX, tags=["studio"], route_class=_CompactValidationRoute)

    @router.get(
        REVIEW_VIDEO_PATH,
        response_class=FileResponse,
        responses={
            status.HTTP_206_PARTIAL_CONTENT: {"description": "The requested byte range."},
            status.HTTP_416_RANGE_NOT_SATISFIABLE: {"description": "Range outside the file."},
            status.HTTP_404_NOT_FOUND: {"description": "Unknown project or no review video."},
            **_MEDIA_UNAUTHORIZED,
            **_STORAGE_FAILED,
        },
    )
    def get_review_video(project_id: UUID) -> FileResponse:
        """Stream the stitched review video; ``Range`` requests make it seekable."""
        with _studio_errors():
            path = _review_video_path(services.store, project_id)
        return FileResponse(path, media_type=_VIDEO_MEDIA_TYPE, headers=_REVALIDATE_HEADERS)

    @router.get(
        NATIVE_CROP_PATH,
        response_class=Response,
        responses={
            status.HTTP_200_OK: {
                "description": "The crop as JPEG or PNG.",
                "content": {"image/jpeg": {}, "image/png": {}},
            },
            status.HTTP_400_BAD_REQUEST: {"description": "Time after the end of the video."},
            status.HTTP_404_NOT_FOUND: {
                "description": "Unknown project, no review video or a missing source clip."
            },
            status.HTTP_500_INTERNAL_SERVER_ERROR: {"description": "The frame is not decodable."},
            status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Too many crops at once."},
            **_MEDIA_UNAUTHORIZED,
        },
    )
    def get_native_crop(
        project_id: UUID, request: Annotated[StudioCropRequest, Query()]
    ) -> Response:
        """Return a native-resolution region of the source frame behind a review video time."""
        with _studio_errors({StudioSourceMissingError: status.HTTP_404_NOT_FOUND}):
            crop = services.loupe.crop(_segment_map(services.store, project_id), request)
        return Response(
            crop.image,
            media_type=crop.media_type,
            headers={
                **_REVALIDATE_HEADERS,
                SOURCE_OFFSET_HEADER: f"{crop.source_offset_sec:.3f}",
                PERIOD_NUMBER_HEADER: str(crop.period_number),
                NATIVE_CROP_RECT_HEADER: ",".join(str(value) for value in crop.crop_rect),
            },
        )

    @router.get(
        CROP_SHEET_PATH,
        response_class=FileResponse,
        responses={
            status.HTTP_200_OK: {
                "description": "The numbered cap crops of the player.",
                "content": {_JPEG_MEDIA_TYPE: {}},
            },
            status.HTTP_404_NOT_FOUND: {"description": "The event has no crop sheet."},
            **_MEDIA_UNAUTHORIZED,
            **_STORAGE_FAILED,
        },
    )
    def get_crop_sheet(project_id: UUID, event_id: UUID, retry: bool = False) -> FileResponse:
        """Return the cap crops behind the player of a draft event.

        ``retry`` selects the sheet of the second player that was tried, if there was one.
        """
        with _studio_errors():
            path = services.analyses.crop_sheet(project_id, event_id, is_retry=retry)
        return FileResponse(path, media_type=_JPEG_MEDIA_TYPE, headers=_REVALIDATE_HEADERS)

    return router


def _review_video_path(store: StudioProjectStore, project_id: UUID) -> Path:
    path = store.review_video(store.get(project_id))
    if path is None:
        raise _review_not_ready(project_id)
    return path


def _segment_map(store: StudioProjectStore, project_id: UUID) -> StudioSegmentMap:
    segment_map = store.get(project_id).stitch_state.segment_map
    if segment_map is None:
        raise _review_not_ready(project_id)
    return segment_map


def _review_not_ready(project_id: UUID) -> StudioReviewNotReadyError:
    return StudioReviewNotReadyError(
        f"Studio project '{project_id}' has no review video; stitch its clips first."
    )


@contextmanager
def _studio_errors(exceptions: Mapping[type[StudioError], int] | None = None) -> Iterator[None]:
    """Translate workspace failures into HTTP errors.

    Args:
        exceptions: Failures that mean something else to this endpoint, with their status.
    """
    try:
        yield
    except ValidationError as exc:
        raise _request_error(exc) from exc
    except StudioError as exc:
        status_by_error = {**_STATUS_BY_ERROR, **(exceptions or {})}
        status_code = status_by_error.get(type(exc), status.HTTP_500_INTERNAL_SERVER_ERROR)
        raise _http_error(status_code, exc) from exc


def _request_error(exc: ValidationError) -> RequestValidationError:
    """Name the fields of a merged project the way the caller sent them."""
    errors = [
        error | {"loc": ("body", *(to_camel(str(part)) for part in error["loc"]))}
        for error in exc.errors()
    ]
    return RequestValidationError(errors)


def _http_error(status_code: int, exc: Exception) -> HTTPException:
    """The raising code guarantees that these messages carry no upstream text or credentials."""
    return HTTPException(status_code=status_code, detail=str(exc))
