import sqlite3
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.library_repository import ReadonlyLibraryRepository
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView


class Reader:
    def __init__(self):
        self.authors = []

    def require_identity(self):
        return '7'

    def close(self):
        pass

    def get_user_works(self, aid, *, lane):
        self.authors.append((aid, lane))
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize('author_id', ['91', None])
async def test_library_viewer_author_from_legacy_database(tmp_path, author_id):
    db = tmp_path / 'library.db'
    with sqlite3.connect(db) as conn:
        conn.executescript('CREATE TABLE works (work_id TEXT, title TEXT, page_count INTEGER, tags TEXT, user_id TEXT, is_deleted INTEGER); CREATE TABLE following_users (user_id TEXT, name TEXT);')
        conn.execute('INSERT INTO works VALUES (?, ?, 1, ?, ?, 0)', ('demo-0001', 'Work', '[]', author_id))
        conn.execute('INSERT INTO following_users VALUES (?, ?)', ('91', 'Author'))
    with ReadonlyLibraryRepository(db, immutable=True) as repo:
        snapshot = repo.library_snapshot()
    reader = Reader()
    services = ApplicationServices(1, live_client=reader)
    services.library = snapshot
    client = Client(ui.page('/_fixs_author_' + (author_id or 'missing')))
    try:
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            view.open_author(author_id or '')
            view.open_page('demo-0001', 0)
            assert view._viewer_state.viewer_open
            handler = next(x.handler for x in view.viewer.author_button._event_listeners.values() if x.type == 'click')
            assert view.viewer.author_button.enabled is bool(author_id)
            assert view.viewer.context_items['author'].enabled is bool(author_id)
            if author_id:
                await handler(None)
                assert not view._viewer_state.viewer_open
                assert view.state.selected_author_id == '91'
            else:
                assert view._viewer_state.viewer_open
            assert view._author_browser is None
            assert reader.authors == []
            view.close()
    finally:
        client.delete()
        services.close()

@pytest.mark.asyncio
async def test_library_viewer_opens_saved_author_without_public_reader(tmp_path):
    db = tmp_path / 'library.db'
    with sqlite3.connect(db) as conn:
        conn.executescript('CREATE TABLE works (work_id TEXT, title TEXT, page_count INTEGER, tags TEXT, user_id TEXT, is_deleted INTEGER); CREATE TABLE following_users (user_id TEXT, name TEXT);')
        conn.execute('INSERT INTO works VALUES (?, ?, 1, ?, ?, 0)', ('demo-0001', 'Work', '[]', '91'))
        conn.execute('INSERT INTO following_users VALUES (?, ?)', ('91', 'Author'))
    with ReadonlyLibraryRepository(db, immutable=True) as repo:
        snapshot = repo.library_snapshot()
    services = ApplicationServices(1)
    services.library = snapshot
    client = Client(ui.page('/_fixs_author_saved'))
    try:
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            view.open_author('91')
            view.open_page('demo-0001', 0)
            assert view._viewer_state.viewer_open
            assert view.viewer.author_button.enabled
            handler = next(x.handler for x in view.viewer.author_button._event_listeners.values() if x.type == 'click')
            await handler(None)
            assert not view._viewer_state.viewer_open
            assert view.state.selected_author_id == '91'
            assert 'Author の作品 1 件' in view.detail_title.text
            assert view._author_browser is None
            view.close()
    finally:
        client.delete()
        services.close()


def test_library_author_click_in_edge(tmp_path):
    import os
    import socket
    import subprocess
    import sys
    import time
    from pathlib import Path
    from playwright.sync_api import sync_playwright

    edge = Path(r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')
    if not edge.is_file():
        pytest.skip('Edge is unavailable')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    assert port != 22430
    env = os.environ.copy()
    env.pop('PYTEST_CURRENT_TEST', None)
    env.update(TEMP=str(tmp_path), TMP=str(tmp_path), LOCALAPPDATA=str(tmp_path), APPDATA=str(tmp_path),
               PYTHONPATH=os.pathsep.join([str(Path(__file__).resolve().parents[1] / 'src'), env.get('PYTHONPATH', '')]))
    process = subprocess.Popen([sys.executable, '-B', str(Path(__file__).with_name('fix_s_browser_server.py')), str(port)],
                               env=env, stdout=subprocess.DEVNULL, stderr=(tmp_path / 'server.log').open('w', encoding='utf-8'))
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=str(edge), headless=True, args=[
                '--disable-background-networking', '--proxy-server=http://127.0.0.1:1'])
            try:
                page = browser.new_page(viewport={'width': 1600, 'height': 900}, service_workers='block')
                page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(f'http://127.0.0.1:{port}/') and not any(route.request.url.lower().split('?')[0].endswith(s) for s in ('.png','.jpg','.webp','.gif')) else route.abort())
                deadline = time.monotonic() + 20
                while True:
                    try:
                        page.goto(f'http://127.0.0.1:{port}/', timeout=2000)
                        break
                    except Exception:
                        if process.poll() is not None or time.monotonic() > deadline:
                            raise
                        time.sleep(.2)
                page.get_by_test_id('library-author-open').first.click(timeout=10000)
                card = page.locator('.pv-library-page-card').first
                card.click(timeout=10000)
                viewer = page.locator('.pv-viewer-overlay')
                viewer.wait_for(state='visible', timeout=10000)
                page.get_by_test_id('viewer-author-open').click(timeout=10000)
                viewer.wait_for(state='hidden', timeout=10000)
                card.wait_for(state='visible', timeout=10000)
                assert 'Author の作品 1 件' in page.get_by_test_id('library-detail-heading').inner_text()
                assert not page.get_by_test_id('author-browse-overlay').is_visible()
            finally:
                browser.close()
    finally:
        process.terminate()
        process.wait(timeout=10)
