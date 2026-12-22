"""Match Studio endpoints (``/v1/studio/...``)."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from video_analyzer.studio.protocol_image import ProtocolImageError
from video_analyzer.studio.protocol_models import ProtocolParseRequest, ProtocolParseResponse
from video_analyzer.studio.protocol_parser import (
    BaseProtocolParser,
    ProtocolExtractionError,
    ProtocolParserUnavailableError,
)

STUDIO_PREFIX = "/v1/studio"
PROTOCOL_PARSE_PATH = "/protocol/parse"
_REPORTED_ERROR_FIELDS = ("type", "loc", "msg")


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
        response_model=ProtocolParseResponse,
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


def _http_error(status_code: int, exc: Exception) -> HTTPException:
    """The parser guarantees that these messages carry no upstream text or credentials."""
    return HTTPException(status_code=status_code, detail=str(exc))
