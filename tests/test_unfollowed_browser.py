"""UC-0845: the real application on loopback, with synthetic author responses."""
from io import BytesIO
import os
from pathlib import Path
import socket
import subprocess
import sys
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.request import urlopen


def serve(port, directory):
    from nicegui import app, ui
    from PIL import Image
    from pixivvault_nicegui.bootstrap import register_pages
    from pixivvault_nicegui.services import get_services
    from pixivvault_nicegui.ui import unfollowed_authors_view
    from pixivvault_nicegui.unfollowed_authors import UnfollowedAuthor, UnfollowedAuthors

    def local_only(event, args):
        if event == 'socket.connect' and args[1][0] != '127.0.0.1':
            raise AssertionError('external connection')

    sys.addaudithook(local_only)
    buffer = BytesIO()
    Image.effect_noise((180, 180), 60).save(buffer, format='JPEG')
    authors = tuple(UnfollowedAuthor(
        str(n), f'作者 {n}', str(n + 1000), 'illustration',
        f'https://i.pximg.net/{n}.jpg', '代表作', f'https://i.pximg.net/profile/{n}.jpg')
        for n in range(100, 508))
    unfollowed_authors_view.fetch_unfollowed_authors = lambda *a, **kw: UnfollowedAuthors('7', authors)
    reader = SimpleNamespace(require_identity=lambda: '7', close=lambda: None,
                             get_display_image_bytes=lambda url: buffer.getvalue())
    register_pages(live_client=reader, pixiv_download_root=directory / 'downloads', startup_tab='download')
    services = get_services(app)
    sent = []

    async def synthetic_follow(intent, *, author_name, cancelled):
        assert not cancelled()
        sent.append((intent.action, intent.target_id, author_name))
        assert sent == [('follow', '101', '作者 101')]
        return SimpleNamespace(status='confirmed', local_warning=False)

    services.pixiv_actions = SimpleNamespace(
        cached_verified_account_id='7', state=lambda *a: None, execute=synthetic_follow,
        close=lambda: True, shutdown_unverified=False)

    @app.get('/finish')
    def finish():
        app.shutdown()

    ui.run(host='127.0.0.1', port=port, reload=False, show=False, binding_refresh_interval=None)


def test_unfollowed_large_result_survives_and_allows_confirmation(tmp_path):
    from playwright.sync_api import sync_playwright, expect

    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    env = os.environ | {'NICEGUI_SCREEN_TEST_PORT': str(port), 'TEMP': str(tmp_path), 'TMP': str(tmp_path)}
    with (tmp_path / 'app.log').open('w') as log, subprocess.Popen(
        [sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), str(port), str(tmp_path)],
        cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    ) as server:
        try:
            deadline = monotonic() + 20
            while True:
                try:
                    with urlopen(origin + '/healthz', timeout=1):
                        break
                except OSError:
                    assert server.poll() is None and monotonic() < deadline
                    sleep(.1)
            with sync_playwright() as runner, runner.chromium.launch(
                headless=True, env=env, args=['--disable-background-networking', '--no-proxy-server',
                    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
            ) as browser:
                page = browser.new_page(viewport={'width': 1600, 'height': 900}, service_workers='block')
                page.route('**/*', lambda route: route.continue_()
                           if route.request.url.startswith(origin + '/') else route.abort())
                page.set_default_timeout(8000)
                navigations = []
                page.on('framenavigated', lambda frame: navigations.append(frame.url)
                        if frame == page.main_frame else None)
                page.goto(origin)
                button = page.get_by_test_id
                button('tab-download').click()
                button('unified-details-open').click()
                button('managed-download-unfollowed').click()
                page.evaluate("""() => {
                    window.socket.on('disconnect', reason => window.disconnectReason = reason);
                }""")
                button('unfollowed-fetch').click()
                expect(button('unfollowed-status')).to_have_text('未フォロー作者 408 人')
                # Span two heartbeat intervals, including the delayed reload observed in UC-0845.
                page.wait_for_timeout(8000)
                assert len(navigations) == 1
                assert page.evaluate('window.disconnectReason') is None
                for kind in ('thumb', 'profile'):
                    images = button('unfollowed-' + kind)
                    expect(images).to_have_count(50)
                    assert images.evaluate_all(
                        'nodes => nodes.every(n => (n.querySelector("img") || n).naturalWidth > 0)')
                button('unfollowed-100-follow').click()
                expect(button('unfollowed-100-follow-confirm')).to_be_visible()
                button('unfollowed-100-follow-cancel').click()
                expect(button('unfollowed-100-follow')).to_be_visible()
                expect(button('unfollowed-100-follow')).to_be_enabled()
                button('unfollowed-101-follow').click()
                button('unfollowed-101-follow-confirm').click()
                expect(button('unfollowed-101-status')).to_have_text('Pixivへの変更を確認しました。')
                expect(button('unfollowed-status')).to_have_text('未フォロー作者 408 人')
                expect(button('unified-details-dialog')).to_be_visible()
                assert len(navigations) == 1
        finally:
            if server.poll() is None:
                with urlopen(origin + '/finish', timeout=3):
                    pass
            server.wait(timeout=10)


if __name__ == '__main__':
    serve(int(sys.argv[1]), Path(sys.argv[2]))
