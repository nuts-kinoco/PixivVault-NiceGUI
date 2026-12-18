"""Exercise the shell over loopback with metadata and missing media only."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest


@pytest.fixture(scope='module')
def browser_app(tmp_path_factory):
    from playwright.sync_api import sync_playwright

    directory = tmp_path_factory.mktemp('fix-x')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    assert port != 22430
    origin = f'http://127.0.0.1:{port}'
    environment = os.environ | {
        'APPDATA': str(directory / 'roaming'),
        'LOCALAPPDATA': str(directory / 'local'),
        'TEMP': str(directory),
        'TMP': str(directory),
        'NICEGUI_SCREEN_TEST_PORT': str(port),
        'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
    }
    log_path = directory / 'server.log'
    with log_path.open('w', encoding='utf-8') as log, subprocess.Popen(
        [sys.executable, '-B', '-X', 'utf8', '-u', str(Path(__file__).resolve()),
         str(port), str(directory)],
        env=environment, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    ) as server:
        try:
            deadline = monotonic() + 15
            while True:
                try:
                    with urlopen(origin + '/health', timeout=0.5):
                        break
                except (URLError, TimeoutError):
                    if server.poll() is not None or monotonic() >= deadline:
                        pytest.fail(f'Loopback fixture did not start. See {log_path}')
                    sleep(0.05)
            with sync_playwright() as runner, runner.chromium.launch(
                channel='msedge', headless=True, env=environment,
                args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
            ) as browser:
                yield browser, origin
        finally:
            server.terminate()
            server.wait(timeout=10)


@pytest.fixture
def open_page(browser_app):
    browser, origin = browser_app

    @contextmanager
    def open_at(case):
        with browser.new_context(viewport={'width': 1600, 'height': 900},
                                 reduced_motion='reduce', service_workers='block') as context:
            context.route('**/*', lambda route: route.continue_()
                          if route.request.url.startswith(origin + '/') else route.abort())
            context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                     if route.url.startswith('ws' + origin[4:] + '/') else route.close())
            page = context.new_page()
            page.set_default_timeout(6000)
            yield page, origin + '/' + case

    return open_at


@pytest.mark.parametrize('case,message,registered', [
    ('empty', '追加できる作品はありません', False),
    ('busy', '通信記録を使用中', False),
    ('success', '専用設定に保存しました', True),
])
def test_trend_click_reaches_terminal_status(open_page, case, message, registered):
    from playwright.sync_api import expect

    with open_page(case) as (page, url):
        page.goto(url)
        page.get_by_test_id('tab-recommend').click()
        pill = page.get_by_test_id('recommend-trend-pill-0')
        pill.click()
        expect(page.get_by_test_id('recommend-notice')).to_have_text(re.compile(message))
        expect(page.get_by_test_id('recommend-busy-status')).to_be_hidden()
        expect(pill).to_be_enabled()
        assert page.get_by_test_id('recommend-work-trend_added-88').count() == int(registered)


def test_shelf_toggle_only_rebuilds_the_changed_shelf(open_page):
    from playwright.sync_api import expect

    with open_page('shelf') as (page, url):
        page.goto(url)
        page.get_by_test_id('tab-recommend').click()
        certain = page.get_by_test_id('recommend-section-certain')
        first = certain.get_by_test_id('recommend-work-certain-101')
        unchanged = page.get_by_test_id('recommend-work-superlike-201')
        expect(unchanged).to_be_visible()
        original_id = unchanged.get_attribute('id')
        certain.get_by_role('button', name='この節を開く').click()
        expect(first).to_be_visible()
        elapsed = page.evaluate('window.shelfCardVisible - window.shelfClick')
        print(f'shelf click to DOM (ms): {elapsed:.1f}')
        assert unchanged.get_attribute('id') == original_id
        certain.get_by_role('button', name='この節を閉じる').click()
        expect(first).to_have_count(0)
        assert unchanged.get_attribute('id') == original_id


def test_missing_saved_thumbnail_stops_requesting_the_same_404(open_page):
    from playwright.sync_api import expect

    with open_page('missing') as (page, url):
        responses = []
        page.on('response', lambda response: responses.append(response.status)
                if '/media/101/0/thumb.png' in response.url else None)
        page.goto(url)
        page.get_by_test_id('tab-recommend').click()
        shelf = page.get_by_test_id('recommend-section-certain')
        expect(shelf.get_by_test_id('thumbnail-unavailable')).to_be_visible()
        assert responses == [404]
        print(f'missing image HTTP (ms): {page.evaluate("""() =>
            performance.getEntriesByType('resource')
                .find(entry => entry.name.includes('/media/101/0/thumb.png')).duration
        """):.1f}')
        shelf.get_by_role('button', name='この節を閉じる').click()
        shelf.get_by_role('button', name='この節を開く').click()
        card = shelf.get_by_test_id('recommend-work-certain-101')
        expect(card.get_by_text('サムネイル未取得', exact=True)).to_be_visible()
        assert shelf.get_by_test_id('recommend-thumb-certain-101').count() == 0
        assert responses == [404]


def test_remote_thumbnail_404_is_remembered_only_for_that_source():
    from contextlib import ExitStack
    from dataclasses import replace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
    from pixivvault_nicegui.recommendation_media import RecommendationMediaSnapshot
    from pixivvault_nicegui.recommendation_state import RecommendationWork
    from pixivvault_nicegui.services import ApplicationServices

    reads = []

    def missing(url):
        reads.append(url)
        raise HTTPStatusRejected(404)

    services = ApplicationServices(0)
    services._vault_images = SimpleNamespace(get_image_bytes=missing, close=lambda: None)
    media_app = FastAPI()
    register_media_routes(media_app, services.images)
    first = RecommendationWork('101', author_id='91', illust_type=0,
                               thumbnail_url='https://i.pximg.net/fixture/first.png')
    try:
        with ExitStack() as pins, TestClient(media_app) as client:
            original = RecommendationMediaSnapshot(services, (first,))
            pins.callback(original.close)
            url = original.thumbnail_url('101')
            assert client.get(url).status_code == 404
            assert client.get(url).status_code == 204

            refreshed = RecommendationMediaSnapshot(services, (first,))
            pins.callback(refreshed.close)
            assert refreshed.remote_pin.token != original.remote_pin.token
            assert refreshed.thumbnail_url('101') is None

            moved = replace(first, thumbnail_url='https://i.pximg.net/fixture/moved.png')
            replacement = RecommendationMediaSnapshot(services, (moved,))
            pins.callback(replacement.close)
            assert client.get(replacement.thumbnail_url('101')).status_code == 404
        assert reads == [first.thumbnail_url, moved.thumbnail_url]
    finally:
        services.close()


def test_bookmark_card_sizes_at_1600(open_page):
    from playwright.sync_api import expect

    with open_page('bookmarks') as (page, url):
        page.goto(url)
        page.get_by_test_id('tab-bookmarks').click()
        cards = page.get_by_test_id('bookmark-card')
        expect(cards.first).to_be_visible()
        sizes = {}
        for size in ('large', 'medium', 'small'):
            button = page.get_by_test_id(f'bookmarks-size-{size}')
            button.click()
            expect(button).to_have_attribute('aria-pressed', 'true')
            sizes[size] = cards.first.evaluate("""card => {
                const grid = card.parentElement;
                return [getComputedStyle(grid).gridTemplateColumns.split(' ').length,
                        card.getBoundingClientRect().width,
                        getComputedStyle(grid).getPropertyValue('--pv-max-cols').trim()];
            }""")
        print(f'bookmark sizes [columns, width, cap]: {sizes}')
        assert [entry[0] for entry in sizes.values()] == [6, 8, 8]
        assert sizes['large'][1] > sizes['medium'][1] == sizes['small'][1] >= 170


def _serve(port, directory):
    from nicegui import app, ui
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
    from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.recommendation_state import (
        RecommendationController, RecommendationGroup, RecommendationPreferences,
        RecommendationSnapshot, RecommendationWork,
    )
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.recommend_view import RecommendView
    from pixivvault_nicegui.ui.shell import DemoShell
    from pixivvault_nicegui.ui.theme import CSS

    def protect_socket(event, args):
        if event == 'socket.connect':
            host, port_number, *_ = args[1]
            if host != '127.0.0.1' or port_number == 22430:
                raise AssertionError('Unexpected socket connection')

    sys.addaudithook(protect_socket)
    services = ApplicationServices(0)
    services._cached_remote_bookmarks = tuple(
        Artwork(f'bookmark-{n}', f'Bookmark {n}', 'Author') for n in range(24))

    saved_root = directory / 'saved'
    (saved_root / 'Author(91)').mkdir(parents=True)
    saved = LibrarySnapshot((LibraryWork(Artwork('101', 'Missing source', 'Author'), '91'),))

    class TimedLocalCatalog(ReadonlyLocalMediaCatalog):
        def get(self, *args, **kwargs):
            start = perf_counter()
            try:
                return super().get(*args, **kwargs)
            finally:
                print(f'saved thumbnail lookup (ms): {(perf_counter() - start) * 1000:.2f}')

    register_media_routes(app, services.images)

    def group(key, start):
        return RecommendationGroup(key, key, tuple(
            RecommendationWork(str(n), f'Work {n}', '91') for n in range(start, start + 12)))

    @app.get('/health')
    def health():
        return {'ready': True}

    @ui.page('/{case}')
    def index(case):
        if case in ('shelf', 'missing'):
            services.images.publish(TimedLocalCatalog(saved_root, saved), None)
        else:
            services.images.publish(None, None)
        preferences = RecommendationPreferences(directory / case)
        read_settings = preferences.snapshot

        def timed_settings():
            start = perf_counter()
            try:
                return read_settings()
            finally:
                print(f'{case} saved preference read (ms): {(perf_counter() - start) * 1000:.2f}')

        preferences.snapshot = timed_settings

        def search(*_):
            if case == 'busy':
                raise ManagedNetworkGateBusy()
            if case == 'success':
                return {'works': [{'id': '88', 'user_id': '91', 'title': 'Found'}], 'total': 1}
            return {'works': (), 'total': 0}

        snapshot = RecommendationSnapshot(
            sections=(('certain', (group('Certain', 101),)),
                      ('superlike', (group('SuperLike', 201),))),
            collapsed=frozenset({'certain'}) if case == 'shelf' else frozenset(), unavailable=())
        services.recommendations = RecommendationController(
            SimpleNamespace(load=lambda: snapshot), preferences,
            acquisition=SimpleNamespace(search=search), trend_provider=lambda: [{'tag': 'tag'}])
        if case == 'bookmarks':
            services.preferences = PreferencesStore(directory / case / 'application.sqlite3')
        else:
            services.preferences = None
        ui.add_head_html(f'<style>{CSS}</style>')
        ui.add_head_html("""<script>
            document.addEventListener('click', e => {
                if (e.target.closest('button[aria-label="この節を開く"]')) {
                    window.shelfClick = performance.now();
                    const settle = new MutationObserver(() => {
                        if (document.querySelector('[data-testid="recommend-work-certain-101"]')) {
                            window.shelfCardVisible = performance.now();
                            settle.disconnect();
                        }
                    });
                    settle.observe(document.body, {childList: true, subtree: true});
                }
            }, true);
        </script>""")
        DemoShell(services)

    render_shelf = RecommendView._render_shelf

    def timed_shelf(view, kind, slots):
        start = perf_counter()
        try:
            return render_shelf(view, kind, slots)
        finally:
            print(f'{kind} shelf build (ms): {(perf_counter() - start) * 1000:.2f}')

    RecommendView._render_shelf = timed_shelf
    ui.run(host='127.0.0.1', port=port, show=False, reload=False, storage_secret=None,
           access_log=True)


if __name__ == '__main__':
    _serve(int(sys.argv[1]), Path(sys.argv[2]))
