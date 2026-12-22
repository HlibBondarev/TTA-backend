"""Decoding and integrity checks of protocol photos before any paid Gemini call."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from io import BytesIO
from typing import Literal, get_args

from PIL import Image, ImageOps

ProtocolImageMimeType = Literal["image/jpeg", "image/png", "image/webp"]
JPEG_MIME_TYPE: ProtocolImageMimeType = "image/jpeg"

_BYTES_PER_MIB = 1024 * 1024
MAX_PROTOCOL_IMAGE_MIB = 15
MAX_PROTOCOL_IMAGE_BYTES = MAX_PROTOCOL_IMAGE_MIB * _BYTES_PER_MIB

_BASE64_INPUT_BLOCK = 3
_BASE64_OUTPUT_BLOCK = 4
_DATA_URI_SCHEME = "data:"
_DATA_URI_BASE64_MARKER = ";base64"
_MIME_TYPE_ALIASES: dict[str, ProtocolImageMimeType] = {"image/jpg": JPEG_MIME_TYPE}
_SUPPORTED_MIME_TYPES: tuple[ProtocolImageMimeType, ...] = get_args(ProtocolImageMimeType)
_PILLOW_DECODERS: tuple[str, ...] = ("JPEG", "PNG", "WEBP")
# Phone cameras often store JPEG photos in an MPO container (one JPEG followed by extra frames),
# which Pillow reports under its own name although the file is a valid image/jpeg.
_MIME_TYPE_BY_PILLOW_FORMAT: dict[str, ProtocolImageMimeType] = {
    "JPEG": JPEG_MIME_TYPE,
    "MPO": JPEG_MIME_TYPE,
    "PNG": "image/png",
    "WEBP": "image/webp",
}
# JPEG decoders can scale while decoding: the whole stream is still read, at a fraction of the RAM.
_DRAFT_SIZE = (1, 1)

FractionBox = tuple[float, float, float, float]
"""``(left, top, right, bottom)`` as fractions of the image width and height."""

# A score sheet is landscape; anything smaller or upright has no known layout to crop.
_MIN_CROPPABLE_WIDTH_PX = 600
_DETAIL_CROP_QUALITY = 92
_DETAIL_CROP_FORMAT = "JPEG"
_DETAIL_CROP_COLOR_MODE = "RGB"
_TRANSPARENT_COLOR_MODE = "RGBA"
_ALPHA_CHANNEL = "A"
_WHITE_BACKGROUND_RGB = (255, 255, 255)
_EXIF_ORIENTATION_TAG = 274
# These orientations turn the stored pixels by 90 degrees.
_SIDEWAYS_EXIF_ORIENTATIONS = frozenset({5, 6, 7, 8})
_LEFT_ROSTER_BOX: FractionBox = (0.00, 0.34, 0.39, 0.99)
_RIGHT_ROSTER_BOX: FractionBox = (0.60, 0.34, 1.00, 0.99)
_LOWER_TIMELINE_BOX: FractionBox = (0.33, 0.48, 0.65, 0.95)
# The prompt describes the crops in this order.
_DETAIL_CROP_BOXES: tuple[FractionBox, ...] = (
    _LEFT_ROSTER_BOX,
    _RIGHT_ROSTER_BOX,
    _LOWER_TIMELINE_BOX,
)


class ProtocolImageError(ValueError):
    """The supplied protocol image is unusable; the message is safe to return to a caller."""


@dataclass(frozen=True, slots=True)
class ProtocolImage:
    """A protocol image that passed the size, integrity and format checks."""

    data: bytes
    mime_type: ProtocolImageMimeType


def split_data_uri(image_base64: str) -> tuple[ProtocolImageMimeType | None, str]:
    """Split a ``data:image/...;base64,`` URI into its MIME type and base64 payload.

    Args:
        image_base64: Raw base64 text or a base64 data URI.

    Returns:
        The declared MIME type (``None`` for raw base64) and the base64 payload.

    Raises:
        ProtocolImageError: When the URI is not base64-encoded or names an unsupported type.
    """
    text = image_base64.lstrip()
    if text[: len(_DATA_URI_SCHEME)].lower() != _DATA_URI_SCHEME:
        return None, text
    header, separator, payload = text.partition(",")
    declaration = header[len(_DATA_URI_SCHEME) :].strip().lower()
    if not separator or not declaration.endswith(_DATA_URI_BASE64_MARKER):
        raise ProtocolImageError("imageBase64 data URI must be base64-encoded.")
    return _supported_mime_type(declaration.split(";", maxsplit=1)[0]), payload


def decode_protocol_image(
    image_base64: str, expected_mime_type: ProtocolImageMimeType
) -> ProtocolImage:
    """Decode a base64 protocol image and verify its size, integrity and format.

    Args:
        image_base64: Raw base64 text or a base64 data URI; line breaks are ignored.
        expected_mime_type: MIME type the image content must match.

    Returns:
        The verified image.

    Raises:
        ProtocolImageError: When the text is not base64 or the image is empty, larger than
            ``MAX_PROTOCOL_IMAGE_BYTES``, corrupt, or not of the expected type.
    """
    _, payload = split_data_uri(image_base64)
    compact = "".join(payload.split())
    if len(compact) > _max_encoded_length():
        raise _oversized_error()
    try:
        data = base64.b64decode(compact, validate=True)
    except ValueError as exc:
        raise ProtocolImageError("imageBase64 is not valid base64 data.") from exc
    return verify_protocol_image(data, expected_mime_type)


def verify_protocol_image(
    data: bytes, expected_mime_type: ProtocolImageMimeType | None = None
) -> ProtocolImage:
    """Verify raw image bytes; the MIME type is detected from the content.

    Args:
        data: Encoded image bytes.
        expected_mime_type: MIME type the content must match; ``None`` accepts any supported one.

    Returns:
        The verified image with its detected MIME type.

    Raises:
        ProtocolImageError: See :func:`decode_protocol_image`.
    """
    if not data:
        raise ProtocolImageError("The protocol image is empty.")
    if len(data) > MAX_PROTOCOL_IMAGE_BYTES:
        raise _oversized_error()
    detected = _detect_mime_type(data)
    if expected_mime_type is not None and detected != expected_mime_type:
        raise ProtocolImageError(
            f"The protocol image content is {detected}, but {expected_mime_type} was declared."
        )
    return ProtocolImage(data=data, mime_type=detected)


def build_protocol_detail_crops(image: ProtocolImage) -> list[ProtocolImage]:
    """Cut the zoomed details the vision model needs to read thin marks and cramped rows.

    The EXIF rotation of phone photos is applied first, so the crop areas match the upright sheet.

    Args:
        image: Verified protocol image.

    Returns:
        JPEG crops of the left roster, the right roster and the lower center of the chronological
        table, in this order. Empty for a small or non-landscape image.
    """
    with Image.open(BytesIO(image.data), formats=_PILLOW_DECODERS) as source:
        width, height = _upright_size(source)
        if width < _MIN_CROPPABLE_WIDTH_PX or width <= height:
            return []
        sheet = _flatten(ImageOps.exif_transpose(source))
    return [_crop_detail(sheet, box) for box in _DETAIL_CROP_BOXES]


def _upright_size(source: Image.Image) -> tuple[int, int]:
    """Size after the EXIF rotation, read from the metadata.

    Pillow decodes the pixels here only for a PNG without EXIF data ahead of them.
    """
    width, height = source.size
    if source.getexif().get(_EXIF_ORIENTATION_TAG) in _SIDEWAYS_EXIF_ORIENTATIONS:
        return height, width
    return width, height


def _flatten(upright: Image.Image) -> Image.Image:
    """Convert to RGB; transparent areas become white, so black ink on them stays readable."""
    if not upright.has_transparency_data:
        return upright.convert(_DETAIL_CROP_COLOR_MODE)
    rgba = upright.convert(_TRANSPARENT_COLOR_MODE)
    sheet = Image.new(_DETAIL_CROP_COLOR_MODE, rgba.size, _WHITE_BACKGROUND_RGB)
    sheet.paste(rgba, mask=rgba.getchannel(_ALPHA_CHANNEL))
    return sheet


def _crop_detail(sheet: Image.Image, box: FractionBox) -> ProtocolImage:
    """Encode one area of the upright sheet as a JPEG image."""
    left, top, right, bottom = box
    width, height = sheet.size
    area = (
        round(left * width),
        round(top * height),
        round(right * width),
        round(bottom * height),
    )
    buffer = BytesIO()
    sheet.crop(area).save(buffer, format=_DETAIL_CROP_FORMAT, quality=_DETAIL_CROP_QUALITY)
    return ProtocolImage(data=buffer.getvalue(), mime_type=JPEG_MIME_TYPE)


def _detect_mime_type(data: bytes) -> ProtocolImageMimeType:
    """Fully check the image and return the MIME type of its content."""
    try:
        with Image.open(BytesIO(data), formats=_PILLOW_DECODERS) as image:
            image_format = image.format or ""
            image.verify()
        # verify() leaves the image unusable and does not notice a truncated JPEG, so the pixel
        # data is decoded once from a fresh handle.
        with Image.open(BytesIO(data), formats=_PILLOW_DECODERS) as image:
            image.draft(None, _DRAFT_SIZE)
            image.load()
    except Exception as exc:
        # Pillow decoders raise many unrelated types for broken files (OSError, SyntaxError,
        # struct.error, DecompressionBombError, ...); all of them mean "not a usable image".
        raise ProtocolImageError(
            "The protocol image is corrupt or is not a supported image "
            f"({', '.join(_SUPPORTED_MIME_TYPES)})."
        ) from exc
    return _MIME_TYPE_BY_PILLOW_FORMAT[image_format]


def _supported_mime_type(declared: str) -> ProtocolImageMimeType:
    normalized = _MIME_TYPE_ALIASES.get(declared, declared)
    for supported in _SUPPORTED_MIME_TYPES:
        if normalized == supported:
            return supported
    raise ProtocolImageError(
        f"imageBase64 data URI must declare one of: {', '.join(_SUPPORTED_MIME_TYPES)}."
    )


def _max_encoded_length() -> int:
    """Length of the base64 text that encodes exactly ``MAX_PROTOCOL_IMAGE_BYTES`` bytes."""
    blocks = -(-MAX_PROTOCOL_IMAGE_BYTES // _BASE64_INPUT_BLOCK)
    return blocks * _BASE64_OUTPUT_BLOCK


def _oversized_error() -> ProtocolImageError:
    return ProtocolImageError(f"The protocol image exceeds {MAX_PROTOCOL_IMAGE_MIB} MiB.")
