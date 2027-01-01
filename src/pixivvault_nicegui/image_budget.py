"""Shared admission for still-image pixels; encoded limits remain per source.

A Pillow RGB/RGBA surface can use four bytes/pixel. Keep one such surface
within 256 MiB (four working surfaces = 1 GiB), and serialize larger decodes
across save, display and analysis workers. This is a pixel budget, not a
process RSS limit: buffers, codec scratch space and the browser are separate.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from io import BytesIO
from threading import BoundedSemaphore

from PIL import Image, WebPImagePlugin

MAX_ORIGINAL_PIXELS = 256 * 1024**2 // 4
MAX_ORIGINAL_SIDE = 65_535  # Bound row tables and pathological single-axis images.
MAX_PARALLEL_PIXELS = 28_000_000  # Keep existing concurrency for ordinary images.
_LARGE_DECODE = BoundedSemaphore(1)
_STILL_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP")


class DimensionLimit(ValueError):
    """An image is outside the permitted canvas budget."""


def dimensions_ok(width, height, *, max_pixels=MAX_ORIGINAL_PIXELS):
    if (type(width) is not int or not 0 < width <= MAX_ORIGINAL_SIDE
            or type(height) is not int or not 0 < height <= MAX_ORIGINAL_SIDE):
        return False
    pixels = width * height
    pillow_limit = Image.MAX_IMAGE_PIXELS
    return (pixels <= MAX_ORIGINAL_PIXELS and pixels <= max_pixels
            and (pillow_limit is None or pixels <= pillow_limit))


def decode_slot(width, height, *, max_pixels=MAX_ORIGINAL_PIXELS):
    if not dimensions_ok(width, height, max_pixels=max_pixels):
        raise DimensionLimit("image dimensions rejected")
    return _LARGE_DECODE if width * height > MAX_PARALLEL_PIXELS else nullcontext()


@contextmanager
def open_bounded_image(data, *, formats=_STILL_FORMATS, max_pixels=MAX_ORIGINAL_PIXELS):
    """Callers must do file, network and application-lock work outside the slot."""
    with ExitStack() as stack:
        expected = None
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            # In pinned Pillow 13 the WebP decoder allocates a canvas in open(),
            # before our normal size check. Use the same header parser first.
            expected = WebPImagePlugin._get_size(data[:30])
            if expected is None:
                raise ValueError("invalid WebP header")
            stack.enter_context(decode_slot(*expected, max_pixels=max_pixels))
        try:
            image = Image.open(BytesIO(data), formats=formats)
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise DimensionLimit("image dimensions rejected") from None
        try:
            if expected is None:
                stack.enter_context(decode_slot(*image.size, max_pixels=max_pixels))
            elif image.size != expected:
                raise ValueError("WebP canvas dimensions changed")
            yield image
        finally:
            # Image.__exit__ alone leaves the decoded core alive in the caller.
            image.close()
            if isinstance(image, WebPImagePlugin.WebPImageFile):
                # Pillow 13 also retains the native animation decoder on close.
                image._decoder = None


def thumbnail_png(image):
    """Shrink a checked image inside its slot, before color conversion."""
    size = (192, 192)
    image.draft("RGB", size)
    image.thumbnail(size)
    output = BytesIO()
    mode = "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
    image.convert(mode).save(output, format="PNG")
    return output.getvalue()
