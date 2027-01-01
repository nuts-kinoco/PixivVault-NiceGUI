"""Image endpoints: FastAPI sync handlers run in its threadpool."""

from __future__ import annotations

import re
from io import BytesIO
from uuid import uuid4
from weakref import WeakValueDictionary

from fastapi import HTTPException, Request
from fastapi.responses import Response
from PIL import Image

from .crash_evidence import begin_library_thumbnail, record_startup_phase
from .media import DemoImageCatalog


_GIF_KEY = re.compile(r'[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}')


class ViewerGif:
    """Loopback media retained only while a viewer owns this source."""

    def __init__(self, data: bytes, registry: WeakValueDictionary[str, ViewerGif]):
        if not isinstance(data, bytes):
            raise TypeError('viewer GIF data must be bytes')
        self._registry = registry
        self._key = uuid4().hex
        self.data = data
        self.url = f'/media/viewer-gif/{self._key}.gif'
        registry[self._key] = self

    def close(self) -> None:
        self._registry.pop(self._key, None)


def register_media_routes(app, catalog: DemoImageCatalog, *, current_catalog=None) -> None:
    viewer_gifs: WeakValueDictionary[str, ViewerGif] = WeakValueDictionary()
    app.state.viewer_gifs = viewer_gifs
    if current_catalog is None:
        current_catalog = lambda: catalog

    async def serve_viewer_gif(key: str, request: Request) -> Response:
        if _GIF_KEY.fullmatch(key) is None:
            raise HTTPException(status_code=404)
        # The app owns the lookup and the catalog closes with its services.
        if getattr(current_catalog(), 'closed', False):
            raise HTTPException(status_code=503)
        source = viewer_gifs.get(key)
        if source is None:
            raise HTTPException(status_code=404)
        headers = {'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'}
        if request.method == 'HEAD':
            headers['Content-Length'] = str(len(source.data))
            return Response(content=b'', media_type='image/gif', headers=headers)
        return Response(content=source.data, media_type='image/gif', headers=headers)

    def serve(work_id: str, page_no: str, variant: str, request: Request) -> Response:
        if variant == 'thumb' and request.method == 'GET':
            number = begin_library_thumbnail(request)
            if number is not None:
                try:
                    return serve_media(work_id, page_no, variant, request)
                finally:
                    record_startup_phase('library_thumb_end', count=number)
        return serve_media(work_id, page_no, variant, request)

    def serve_media(work_id, page_no, variant, request):
        catalog = current_catalog()
        cache_policy = (catalog.cache_control(work_id) if hasattr(catalog, "cache_control")
                        else "private, max-age=3600")
        # Exact originals are only fetched on explicit viewer action. Do not
        # persist them in the browser's long-lived thumbnail cache.
        headers = {"X-Content-Type-Options": "nosniff",
                   "Cache-Control": "private, no-store" if variant == "original" else cache_policy}
        if (not 1 <= len(page_no) <= 4 or not page_no.isascii()
                or not page_no.isdecimal() or (len(page_no) > 1 and page_no.startswith("0"))):
            raise HTTPException(status_code=404)
        try:
            version = request.query_params.get("catalog")
            shelf_media = request.query_params.get('shelf_media')
            if shelf_media is not None:
                read = getattr(catalog, 'get_shelf_versioned', None)
                if read is None:
                    raise ValueError('saved media snapshot required')
                blob = read(version, work_id, int(page_no), variant, shelf_media,
                            cached_only=request.method == 'HEAD' or request.query_params.get('verified_view') == '1')
            elif request.method == "HEAD" and hasattr(catalog, "metadata_versioned"):
                blob = catalog.metadata_versioned(version, work_id, int(page_no), variant)
            elif request.query_params.get('verified_view') == '1':
                if not hasattr(catalog, 'get_versioned'):
                    raise ValueError('verified view snapshot required')
                blob = catalog.get_versioned(version, work_id, int(page_no), variant, verified_view=True)
            elif (version is not None and page_no == '0' and variant == 'thumb'
                  and request.query_params.get('recommend_thumb') == '1'
                  and hasattr(catalog, 'get_recommendation_thumbnail')):
                blob = catalog.get_recommendation_thumbnail(version, work_id)
                if blob is None:
                    return Response(status_code=204, headers=headers)
            elif hasattr(catalog, "get_versioned"):
                blob = catalog.get_versioned(version, work_id, int(page_no), variant)
            elif version is not None:
                raise ValueError("unknown image snapshot")
            else:
                blob = catalog.get(work_id, int(page_no), variant)
        except ValueError:
            raise HTTPException(status_code=404) from None
        except RuntimeError:
            raise HTTPException(status_code=503) from None
        headers["ETag"] = blob.etag
        if any(value.strip() in (blob.etag, "W/" + blob.etag, "*")
               for value in request.headers.get("if-none-match", "").split(",")):
            return Response(status_code=304, headers=headers)
        if request.method == "HEAD":
            headers["Content-Length"] = str(len(blob.data))
            if shelf_media is not None and variant == 'view' and request.query_params.get('verified_view') == '1':
                try:
                    with Image.open(BytesIO(blob.data)) as image:
                        if not getattr(image, 'is_animated', False):
                            headers['X-PV-Image-Size'] = f'{image.width}x{image.height}'
                except (OSError, ValueError, Image.DecompressionBombError):
                    pass  # Unknown dimensions cannot reserve renderer memory.
            return Response(content=b"", media_type=blob.media_type, headers=headers)
        return Response(content=blob.data, media_type=blob.media_type, headers=headers)

    app.add_api_route("/media/{work_id}/{page_no}/{variant}.png", serve, methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route('/media/viewer-gif/{key}.gif', serve_viewer_gif, methods=['GET', 'HEAD'], include_in_schema=False)
