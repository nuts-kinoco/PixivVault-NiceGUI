from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from nicegui import Client, ui

from pixivvault_nicegui import image_original
from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.media_routes import register_media_routes
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from test_author_shelf_rollout_20261201 import _fixture_shelf


@pytest.mark.asyncio
@pytest.mark.parametrize('moved', [False, True])
@pytest.mark.parametrize('kind', ['png', 'bmp'])
@pytest.mark.parametrize('fault', [None, 'replace', 'missing', 'content_mismatch'])
async def test_resumed_media_get_reuses_exact_previously_decoded_content(tmp_path, monkeypatch, moved, fault, kind):
    root = tmp_path / 'source'
    root.mkdir()
    svc, _, cache = _fixture_shelf(root, third_page=True)
    if kind == 'bmp':
        from io import BytesIO
        from zipfile import ZipFile
        from PIL import Image
        raw = BytesIO()
        Image.new('RGB', (32, 32), 'blue').save(raw, format='BMP')
        with ZipFile(root / 'Archive(92).zip', 'w') as archive:
            for page in range(3):
                archive.writestr(f'Art(101)/101_p{page}.png', raw.getvalue())
    app = FastAPI()
    register_media_routes(app, svc.images)
    client = Client(ui.page('/_resumed_http_proof'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            try:
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                shelf.open('101', 2)
                content = shelf.local_pin.get('101', 2).data
                shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
                hub.hide()
                if moved:
                    destination = tmp_path / 'moved'
                    destination.mkdir()
                    (destination / 'Archive(92).zip').write_bytes((root / 'Archive(92).zip').read_bytes())
                    root = destination
                fresh = ReadonlyLocalMediaCatalog(root, svc.library_snapshot())
                svc.images.publish(fresh, None)
                hub.show_saved('92', 'Archive')
                await shelf.resume('101', shelf.state, shelf.local_pin)
                assert shelf.state.selected_page == 2
                if fault == 'replace':
                    from zipfile import ZipFile
                    from test_local_media_adapter import png
                    with ZipFile(root / 'Archive(92).zip', 'w') as archive:
                        archive.writestr('Art(101)/101_p2.png', png('green'))
                elif fault == 'missing':
                    (root / 'Archive(92).zip').rename(root / 'unavailable.zip')
                elif fault == 'content_mismatch':
                    from test_local_media_adapter import png
                    read = fresh._read_source_bytes
                    def other_bytes(*args, **kwargs):
                        _, receipt = read(*args, **kwargs)
                        return png('purple'), receipt
                    monkeypatch.setattr(fresh, '_read_source_bytes', other_bytes)
                flags = []
                verify = image_original.verified_view_blob
                def observed(*args, **kwargs):
                    flags.append(kwargs.get('already_decoded', False))
                    return verify(*args, **kwargs)
                monkeypatch.setattr(image_original, 'verified_view_blob', observed)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as http:
                    response = await http.get(shelf._image_url)
                if fault is not None:
                    assert response.status_code == (404 if fault == 'replace' else 503)
                    assert not flags
                    return
                assert response.status_code == 200 and response.content == content
                assert flags == [kind == 'png'], 'PNG reuses its proof while BMP keeps conversion'
                flags.clear()
                shelf.local_pin.get('101', 0)
                assert flags == [False], 'ordinary pages still require their normal full decode'
                assert cache.stats()['bytes'] <= cache.stats()['limit']
            finally:
                hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()
