"""Image endpoints: FastAPI sync handlers run in its threadpool."""

from __future__ import annotations

import re
from uuid import uuid4
from weakref import WeakValueDictionary

from fastapi import HTTPException, Request
from fastapi.responses import Response
from nicegui import Client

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
    app.state.recommendation_open = True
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

    async def open_recommendation(client_id: str, card_id: int, epoch: int,
                                  sequence: int, request: Request) -> Response:
        # A card can start this image request only in its connected page.
        if (request.headers.get('sec-fetch-site') != 'same-origin'
                or request.headers.get('sec-fetch-dest') != 'image'
                or not 0 < sequence <= 2**53 - 1):
            raise HTTPException(status_code=404)
        client = Client.instances.get(client_id)
        if client is None or not client.has_socket_connection:
            raise HTTPException(status_code=404)
        card = client.elements.get(card_id)
        callback = getattr(card, 'open_recommendation_image', None)
        if callback is None or card.is_deleted or await request.is_disconnected():
            raise HTTPException(status_code=404)
        # Pass the canonical path to the viewer. It must confirm the same image
        # node that initiated this request, including the click sequence.
        source = f'/media/recommend-open/{client_id}/{card_id}/{epoch}/{sequence}.png'
        with client:
            blob = await callback(epoch, sequence, source, current_catalog)
        if blob is None or not client.has_socket_connection:
            raise HTTPException(status_code=404)
        return Response(blob.data, media_type=blob.media_type, headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff', 'ETag': blob.etag,
        })

    def serve(work_id: str, page_no: str, variant: str, request: Request) -> Response:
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
            return Response(content=b"", media_type=blob.media_type, headers=headers)
        return Response(content=blob.data, media_type=blob.media_type, headers=headers)

    app.add_api_route('/media/recommend-open/{client_id}/{card_id}/{epoch}/{sequence}.png',
                      open_recommendation, methods=['GET'], include_in_schema=False)
    app.add_api_route("/media/{work_id}/{page_no}/{variant}.png", serve, methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route('/media/viewer-gif/{key}.gif', serve_viewer_gif, methods=['GET', 'HEAD'], include_in_schema=False)
