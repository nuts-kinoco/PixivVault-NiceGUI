"""Validate viewer and original frames without resampling pixels.

All callers must already have validated their own work/page identity, source
permissions and filesystem/URL boundaries. This is a bounded image validator,
not an authorization bypass or an alternate media fetcher.
"""
from __future__ import annotations

from io import BytesIO
import hashlib

from PIL import Image, UnidentifiedImageError

from .image_budget import MAX_ORIGINAL_PIXELS, open_bounded_image
from .media import ImageBlob


MAX_ORIGINAL_BYTES = 24 * 1024 * 1024
MIME_TYPES = {'JPEG': 'image/jpeg', 'PNG': 'image/png',
              'WEBP': 'image/webp', 'GIF': 'image/gif'}
INPUT_FORMATS = (*MIME_TYPES, 'BMP')


def verified_original_blob(
    data: bytes,
    *,
    expected_size=None,
    known_sha256: str | None = None,
    max_pixels: int = MAX_ORIGINAL_PIXELS,
    max_bytes: int = MAX_ORIGINAL_BYTES,
) -> ImageBlob:
    """Full source pixels and actual image dimensions, no resampling.

    Browser-safe formats retain exact encoded source bytes. BMP is losslessly
    converted to PNG, never described as the same encoded source. No user bytes
    enter logs.
    """
    return _verified_blob(data, expected_size, known_sha256, max_pixels, max_bytes, INPUT_FORMATS, decode=False)


def verified_view_blob(
    data: bytes,
    *,
    allow_bmp: bool = False,
    expected_size=None,
    known_sha256: str | None = None,
    max_pixels: int = MAX_ORIGINAL_PIXELS,
    max_bytes: int = MAX_ORIGINAL_BYTES,
    already_decoded: bool = False,
) -> ImageBlob:
    """Validate a viewer frame, reusing a full decode proof for identical bytes."""
    formats = INPUT_FORMATS if allow_bmp else tuple(MIME_TYPES)
    return _verified_blob(data, expected_size, known_sha256, max_pixels, max_bytes, formats, decode=not already_decoded)


def _verified_blob(data, expected_size, known_sha256, max_pixels, max_bytes, formats, *, decode):
    if type(data) is not bytes or not 0 < len(data) <= max_bytes:
        raise ValueError('original image exceeds bounded source size')
    converted_bytes = False
    try:
        with open_bounded_image(data, formats=formats, max_pixels=max_pixels) as image:
            width, height = image.size
            if expected_size is not None and image.size != tuple(expected_size):
                raise ValueError('original image dimensions changed')
            if image.format == 'BMP':
                # BMP is present in legacy folders/ZIPs but is not a dependable
                # browser media type. Preserve pixels/dimensions, never resize.
                converted = BytesIO()
                image.save(converted, format='PNG')
                browser_data = converted.getvalue()
                if not 0 < len(browser_data) <= max_bytes:
                    raise ValueError('converted original image exceeds limit')
                media_type = 'image/png'
                converted_bytes = True
            else:
                media_type = MIME_TYPES.get(image.format)
                if media_type is None:
                    raise ValueError('unsupported browser image format')
                if decode:
                    # JPEG draft scales the decoded pixels but still consumes
                    # the compressed stream, including progressive scans.
                    # Serve the original bytes and keep the full-size limits above.
                    if image.format == 'JPEG':
                        image.draft(None, (max(1, width // 8), max(1, height // 8)))
                    image.load()
                else:
                    image.verify()
                browser_data = data
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError('original image could not be verified') from exc
    digest = known_sha256 if (known_sha256 and not converted_bytes) else hashlib.sha256(browser_data).hexdigest()
    return ImageBlob(browser_data, media_type, '"' + digest + '"')
