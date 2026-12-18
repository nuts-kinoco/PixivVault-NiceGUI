import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.gallery import GalleryView
from pixivvault_nicegui.ui.theme import CSS
from test_p3_viewer_author import Reader, services


@pytest.mark.asyncio
@pytest.mark.parametrize('close_method', ['escape', 'close'])
async def test_pending_viewer_is_a_full_window_modal_until_closed(monkeypatch, close_method):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    svc = services(Reader())
    client = Client(ui.page('/formal3-f14-pending'))
    try:
        with client:
            view = GalleryView(svc)
            view.open('102')  # no browser load event: the image remains pending
            viewer = view.viewer
            assert viewer.root.props['data-viewer-pending'] == 'true'
            assert viewer.root.props['aria-hidden'] == 'false'
            assert 'hidden' in viewer.root.classes
            assert viewer.root.style.get('position') == 'fixed'
            assert viewer.root.style.get('inset') == '0'
            pending_rule = CSS.split('.pv-viewer-overlay.hidden[data-viewer-pending=true] {', 1)[1].split('}', 1)[0]
            assert 'pointer-events:auto' in pending_rule
            assert ('@layer quasar_importants {\n'
                    '  .pv-viewer-overlay.hidden[data-viewer-pending=true] { display:flex !important; }') in CSS
            assert not viewer.previous_page.visible and not viewer.next_page.visible
            if close_method == 'escape':
                view._on_key(SimpleNamespace(args='escape'))
            else:
                view.close_viewer()
            assert viewer.root.props['data-viewer-pending'] == 'false'
            assert viewer.root.props['aria-hidden'] == 'true'
            assert 'hidden' in viewer.root.classes
    finally:
        client.delete()

@pytest.mark.asyncio
async def test_history_viewer_uses_the_same_pending_modal(monkeypatch):
    from pixivvault_nicegui.ui.view_history_view import HeaderHistoryHost, ViewHistoryView

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    svc = services(Reader())
    client = Client(ui.page('/formal3-f14-history'))
    try:
        with client:
            shell = SimpleNamespace(services=svc, content=ui.column(), closed=False)
            history = ViewHistoryView(HeaderHistoryHost(shell, None), None)
            selection = SimpleNamespace(closed=False, artwork=svc.artworks[0], images=svc.images,
                                        close=lambda: None, deferred_view_pages=False)
            history.viewer.show(selection, card_size='medium')
            viewer = history.viewer.viewer
            assert viewer.root.props['data-testid'] == 'view-history-viewer'
            assert viewer.root.props['data-viewer-pending'] == 'true'
            assert viewer.root.props['aria-hidden'] == 'false'
            assert viewer.previous_page.visible and viewer.next_page.visible
            tips = [el.text for el in viewer.root.descendants() if isinstance(el, ui.tooltip)]
            assert any('前' in text for text in tips)
            assert any('次' in text for text in tips)
            history.viewer.close_viewer()
            assert viewer.root.props['data-viewer-pending'] == 'false'
            history.close()
    finally:
        client.delete()

@pytest.mark.asyncio
async def test_pending_metadata_also_keeps_viewer_modal(monkeypatch):
    from threading import Event
    from pixivvault_nicegui import viewer_metadata

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    started, release = Event(), Event()

    class SlowRead:
        def __init__(self, *args, **kwargs):
            pass

        def prepare_pages(self, page):
            started.set()
            assert release.wait(5)
            return ()

    monkeypatch.setattr(viewer_metadata, 'ViewerRead', SlowRead)
    svc = services(Reader())
    svc.external_vault = object()
    client = Client(ui.page('/formal3-f14-metadata'))
    task = None
    try:
        with client:
            view = GalleryView(svc)
            monkeypatch.setattr(view, '_uses_stage2', lambda _: True)
            view.open('102')
            task = view._stage2_task
            assert await asyncio.to_thread(started.wait, 3)
            assert not task.done()
            assert view.viewer.root.props['data-viewer-pending'] == 'true'
            assert view.viewer.root.props['aria-hidden'] == 'false'
            assert view.viewer_image.props['src'] == ''
            view.close_viewer()
            assert view.viewer.root.props['data-viewer-pending'] == 'false'
    finally:
        release.set()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        client.delete()
