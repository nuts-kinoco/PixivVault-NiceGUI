"""Non-viewer focus, with real NiceGUI widgets in a data-free loopback harness."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest


ORIGIN = 'http://127.0.0.1:22455'


def _serve():
    from nicegui import app, ui
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.ui.job_views import QueueView
    from pixivvault_nicegui.ui.management_dialog import install_focus_recovery

    @app.get('/ready')
    def ready():
        return 'ready'

    @ui.page('/queue')
    async def queue():
        def fail(*_):
            raise RuntimeError('test-only runner failure')

        service = JobService(fail)
        app.on_shutdown(service.close)
        service.enqueue('demo', '1', title='text-only test job')
        async with asyncio.timeout(5):
            while service.snapshot()[0].state != 'error':
                await asyncio.sleep(0.01)

        install_focus_recovery(ui.context.client)
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None), failed_only=True)

    ui.run(host='127.0.0.1', port=22455, reload=False, show=False, favicon='data:,')


@pytest.fixture(scope='module')
def browser(tmp_path_factory):
    playwright = pytest.importorskip('playwright.sync_api')
    scratch = tmp_path_factory.mktemp('overlay-harness')
    src = Path(__file__).resolve().parents[1] / 'src'
    env = dict(os.environ, PYTHONPATH=str(src), PYTHONDONTWRITEBYTECODE='1',
               NICEGUI_STORAGE_PATH=str(scratch / 'nicegui'), NICEGUI_SCREEN_TEST_PORT='22455',
               HOME=str(scratch), APPDATA=str(scratch / 'roaming'),
               LOCALAPPDATA=str(scratch / 'local'), TEMP=str(scratch), TMP=str(scratch))
    with playwright.sync_playwright() as runner:
        if not Path(runner.chromium.executable_path).is_file():
            pytest.skip('Playwright Chromium is unavailable')
        with (scratch / 'server.log').open('w+', encoding='utf-8') as log:
            server = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve())],
                                      cwd=scratch, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        with urlopen(ORIGIN + '/ready', timeout=0.25) as response:
                            if response.status == 200:
                                break
                    except (TimeoutError, URLError):
                        time.sleep(0.1)
                else:
                    log.seek(0)
                    pytest.fail('Loopback harness did not start:\n' + log.read())
                with runner.chromium.launch(
                    executable_path=runner.chromium.executable_path, headless=True, env=env,
                    args=['--disable-background-networking', '--no-proxy-server',
                          '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
                ) as chromium:
                    yield chromium
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=10)


@pytest.fixture
def widget_page(browser):
    from playwright.sync_api import expect

    with browser.new_context(viewport={'width': 1000, 'height': 720},
                             reduced_motion='reduce', service_workers='block') as context:
        context.route('**/*', lambda route: route.continue_()
                      if route.request.url.startswith(ORIGIN + '/') else route.abort())
        context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                 if route.url.startswith('ws' + ORIGIN[4:] + '/') else route.close())
        page = context.new_page()
        page.set_default_timeout(4000)
        yield page, expect


@pytest.mark.parametrize('open_method, close_method, next_focus', [
    ('keyboard', 'escape', 'failed-clear'),
    ('pointer', 'cancel', 'failed-clear'),
    ('keyboard', 'confirm', 'failed-refresh'),
])
def test_managed_failure_clear_restores_focus_after_dialog(
        widget_page, open_method, close_method, next_focus):
    page, expect = widget_page
    page.goto(ORIGIN + '/queue')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('failed-clear')
    if open_method == 'keyboard':
        opener.press('Enter')
    else:
        opener.click()
    cancel = page.get_by_role('button', name='キャンセル', exact=True)
    expect(cancel).to_be_focused()
    if close_method == 'escape':
        page.keyboard.press('Escape')
    elif close_method == 'cancel':
        cancel.click()
    else:
        page.get_by_test_id('managed-failed-clear-confirm').press('Enter')
    expect(cancel).to_be_hidden()
    if close_method == 'confirm':
        expect(opener).to_be_disabled()
    else:
        expect(opener).to_be_enabled()
    expect(page.get_by_test_id(next_focus)).to_be_focused(timeout=1500)


if __name__ == '__main__':
    _serve()
