import os
import subprocess
import sys
from pathlib import Path


def test_summary_browser_refill_during_fetch(tmp_path):
    env = os.environ | {'TEMP': str(tmp_path), 'TMP': str(tmp_path), 'LOCALAPPDATA': str(tmp_path / 'local'), 'APPDATA': str(tmp_path / 'roaming'), 'NICEGUI_STORAGE_PATH': str(tmp_path / 'storage'), 'NICEGUI_SCREEN_TEST_PORT': '0'}
    output = tmp_path / 'browser-subprocess.log'
    # Browser descendants can outlive the Python child and inherit its pipe.
    # A file preserves diagnostics without making communicate wait for EOF.
    with output.open('w', encoding='utf-8') as stream:
        result = subprocess.run([sys.executable, '-B', __file__, str(tmp_path)], env=env,
                                stdout=stream, stderr=subprocess.STDOUT, timeout=60)
    assert result.returncode == 0, output.read_text(encoding='utf-8', errors='replace')


def run(root):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from threading import Thread, Event
    from time import monotonic, sleep
    from nicegui import app, ui
    from nicegui.server import Server
    from fastapi.responses import Response
    from test_gpuarb_remote_media import png
    from playwright.sync_api import sync_playwright, expect
    from z_learning_support_20261118 import FakeReader, FakeServices, candidate, seed_candidates, settled
    from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
    from pixivvault_nicegui.ui.learning_view import LearningView
    from tools.check_library_calendar_slider_owned import deny_external_connections
    deny_external_connections()
    reader = FakeReader()
    started, release = Event(), Event()
    def read(wid, aid):
        started.set()
        assert release.wait(10)
        return {'id': wid, 'userId': aid, 'description': 'example description'}
    reader.get_artwork_metadata_raw = read
    holder = {}
    @app.get('/refill')
    def refill():
        assert started.wait(5)
        view = holder['view']
        with view.client:
            view._summary_descriptions[view.state.current_artwork.work_id] = 'cached description'
            view._summary_sync()
        release.set()
        return {'ok': True}

    service = DiscoveryLearningService(root / 'discovery', reader, following=(), saved_ids=())
    seed_candidates(service, [candidate(0)])
    services = FakeServices(service)
    @app.get('/fake-image/{work_id}/{page}/{kind}')
    def fake_image(work_id: str, page: int, kind: str):
        return Response(png(), media_type='image/png')
    @ui.page('/test')
    async def page():
        view = LearningView(services)
        holder['view'] = view
        view._initial_done = True
        await settled(view)
        view.set_active(True)
        await settled(view)
    server = Thread(target=lambda: ui.run(host='127.0.0.1', port=0, show=False, reload=False, show_welcome_message=False))
    server.start()
    try:
        deadline = monotonic() + 15
        while not getattr(Server, 'instance', None) or not Server.instance.started:
            assert monotonic() < deadline
            sleep(.05)
        port = Server.instance.servers[0].sockets[0].getsockname()[1]
        origin = f'http://127.0.0.1:{port}'
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(str(root / 'browser'), headless=True, args=['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
            try:
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
                page = context.new_page()
                page.goto(origin + '/test')
                button = page.get_by_test_id('learning-summary-toggle')
                expect(button).to_have_text('概要を取得', timeout=10000)
                expect(page.locator('img[alt=判定対象の作品画像]')).to_have_js_property('naturalWidth', 240, timeout=10000)
                button.click()
                page.evaluate("fetch('/refill')")
                expect(page.get_by_test_id('learning-summary-board')).to_be_visible(timeout=10000)
                expect(page.get_by_test_id('learning-summary-body')).to_contain_text('example description')
            finally:
                context.close()
    finally:
        app.shutdown()
        server.join(15)
        service.close()


if __name__ == '__main__':
    run(Path(sys.argv[1]))
