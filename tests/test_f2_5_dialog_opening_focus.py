"""The first visible frame of a real Quasar dialog already has useful focus."""
import os
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import urlopen

import pytest

PORT = 22465
ORIGIN = f'http://127.0.0.1:{PORT}'


def serve():
    from nicegui import app, ui
    from pixivvault_nicegui.ui.management_dialog import managed_dialog

    @app.get('/ready')
    def ready():
        return 'ok'

    @ui.page('/{kind}')
    def page(kind: str):
        opener = ui.button('確認を開く').props('data-testid=opening-origin')
        ui.element('input').props('type=text aria-label=他の操作 data-testid=elsewhere')
        overlay = (managed_dialog() if kind in ('plain', 'no-refocus')
                   else managed_dialog(return_focus=opener))
        if kind == 'no-refocus':
            overlay.props('no-refocus')
        with overlay.props('data-testid=opening-dialog') as dialog, ui.card():
            ui.label('確認')
            if kind == 'explicit':
                ui.button('キャンセル', on_click=dialog.close).props('autofocus data-testid=opening-cancel')
            else:
                ui.button('閉じる', on_click=dialog.close).props('data-testid=opening-cancel')
            if kind in ('plain', 'no-refocus'):
                ui.button('確定', on_click=dialog.close).props('data-testid=opening-confirm')
        opener.on_click(dialog.open)

    ui.run(host='127.0.0.1', port=PORT, reload=False, show=False, favicon='data:,')


@contextmanager
def harness(tmp, runnable, entry_file=__file__):
    src = Path(os.environ.get('PV_F25_SRC', str(Path(__file__).resolve().parents[1] / 'src')))
    env = dict(os.environ, PYTHONPATH=str(src), PYTHONDONTWRITEBYTECODE='1',
               NICEGUI_STORAGE_PATH=str(tmp / 'storage'), NICEGUI_SCREEN_TEST_PORT=str(PORT), HOME=str(tmp), TEMP=str(tmp), TMP=str(tmp),
               APPDATA=str(tmp / 'roaming'), LOCALAPPDATA=str(tmp / 'local'))
    with (tmp / 'server.log').open('w+', encoding='utf8') as log:
        server = subprocess.Popen([sys.executable, '-B', entry_file], cwd=tmp, env=env,
                                  stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while server.poll() is None and time.monotonic() < deadline:
                try:
                    with urlopen(ORIGIN + '/ready', timeout=.25):
                        break
                except OSError:
                    time.sleep(.1)
            else:
                log.seek(0)
                pytest.fail('loopback server failed: ' + log.read())
            with runnable.sync_playwright() as runner:
                browser_path = os.environ.get('PV_F25_BROWSER', runner.chromium.executable_path)
                if not Path(browser_path).is_file():
                    pytest.skip('Playwright Chromium is unavailable')
                with runner.chromium.launch(executable_path=browser_path, env=env, headless=True,
                        args=['--disable-background-networking', '--no-proxy-server',
                              '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as browser:
                    yield browser
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=10)


@pytest.fixture(scope='module')
def browser(tmp_path_factory):
    with harness(tmp_path_factory.mktemp('f2-5-open-focus'), pytest.importorskip('playwright.sync_api')) as instance:
        yield instance


@contextmanager
def page_for(browser, route):
    with browser.new_context(service_workers='block') as ctx:
        ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(ORIGIN + '/') else r.abort())
        ctx.route_web_socket('**/*', lambda r: r.connect_to_server()
                             if r.url.startswith('ws' + ORIGIN[4:] + '/') else r.close())
        page = ctx.new_page()
        page.set_default_timeout(4000)
        page.goto(ORIGIN + route)
        page.wait_for_function('window.did_handshake === true')
        yield page


def collect_opening(page, selector):
    page.evaluate('''selector => {
        window.openingFrames = [];
        const schedule = () => {
            const scope = document.querySelector(selector);
            if (!scope?.checkVisibility({visibilityProperty:true})) {
                requestAnimationFrame(schedule);
                return;
            }
            const record = () => window.openingFrames.push({
                tag: document.activeElement.tagName,
                target: document.activeElement.dataset.testid || null,
                covered: scope.contains(document.activeElement),
            });
            record();
            setTimeout(record, 120);
            setTimeout(record, 380);
        };
        requestAnimationFrame(schedule);
    }''', selector)


@pytest.mark.parametrize('kind', ['implicit', 'explicit'])
@pytest.mark.parametrize('opener_input', ['mouse', 'keyboard'])
def test_initial_focus_inside_on_first_visible_frame(browser, kind, opener_input):
    with page_for(browser, '/' + kind) as page:
        opening = page.get_by_test_id('opening-origin')
        scope = '[data-testid=opening-dialog] .q-dialog__inner'
        collect_opening(page, scope)
        if opener_input == 'mouse':
            opening.click()
        else:
            opening.press('Enter')
        page.wait_for_function('window.openingFrames.length === 3')
        records = page.evaluate('window.openingFrames')
        assert all(frame['covered'] and frame['tag'] != 'BODY' for frame in records), records
        if kind == 'explicit':
            assert all(frame['target'] == 'opening-cancel' for frame in records), records
        page.keyboard.press('Escape')
        page.wait_for_function("""document.activeElement.dataset.testid === 'opening-origin'""")
        page.locator(scope).wait_for(state='hidden')


@pytest.mark.parametrize('cancel_by', ['keyboard', 'pointer', 'existing-focus'])
def test_pending_opening_never_overrides_later_focus(browser, cancel_by):
    with page_for(browser, '/implicit') as page:
        page.get_by_test_id('opening-origin').focus()
        page.evaluate("""() => window.pvFocus.focusOnOpen(() => document.getElementById('late-focus-test'))""")
        if cancel_by == 'keyboard':
            page.keyboard.press('Tab')
        elif cancel_by == 'pointer':
            page.get_by_test_id('elsewhere').click()
        else:
            page.get_by_test_id('elsewhere').focus()
        page.evaluate('''() => {
            const late = document.createElement('div');
            late.id = 'late-focus-test';
            late.innerHTML = '<button data-autofocus>Not the selected control</button>';
            document.body.append(late);
        }''')
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert page.evaluate("document.activeElement.dataset.testid") == 'elsewhere'


@pytest.mark.parametrize('kind', ['plain', 'no-refocus'])
@pytest.mark.parametrize('dismiss', ['button', 'confirm', 'escape', 'outside'])
def test_shared_dialog_dismissal_returns_to_the_opening_control(browser, kind, dismiss):
    with page_for(browser, '/' + kind) as page:
        opener = page.get_by_test_id('opening-origin')
        opener.click()
        scope = page.locator('[data-testid=opening-dialog] .q-dialog__inner')
        scope.wait_for(state='visible')
        page.wait_for_function("document.querySelector('[data-testid=opening-dialog] .q-dialog__inner')?.contains(document.activeElement)")
        if dismiss in ('button', 'confirm'):
            page.get_by_test_id('opening-cancel' if dismiss == 'button' else 'opening-confirm').click()
        elif dismiss == 'escape':
            page.keyboard.press('Escape')
        else:
            page.mouse.click(1200, 700)
        scope.wait_for(state='hidden')
        page.wait_for_function("document.activeElement.dataset.testid === 'opening-origin'")


if __name__ == '__main__':
    serve()
