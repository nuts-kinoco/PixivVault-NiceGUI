"""P8: フォーカスが外れていても学習・ビューアのキー操作が効くこと（およびモーダル/入力欄ガード）。"""
from __future__ import annotations

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.gallery import GalleryView
from pixivvault_nicegui.ui.learning_view import LearningView


def _script_source() -> str:
    from pixivvault_nicegui.ui.global_shortcuts import GLOBAL_SHORTCUTS_JS
    return GLOBAL_SHORTCUTS_JS


def test_viewer_and_learning_install_global_shortcuts_on_client():
    services = ApplicationServices(count=3)
    client = Client(ui.page('/_p8_shortcuts_install'))
    try:
        with client:
            gallery = GalleryView(services)
            learning = LearningView(services)
            assert getattr(client, '_pv_global_shortcuts', False) is True
            assert gallery.viewer.root.props.get('data-pv-viewer-shortcuts') == 'true'
            assert learning.root.props.get('data-pv-learning-shortcuts') == 'true'
            learning.close()
            gallery.close()
    finally:
        client.delete()
        services.close()


def test_global_shortcuts_browser_when_focus_is_outside_viewer_and_learning(tmp_path):
    playwright_sync = pytest.importorskip('playwright.sync_api')
    script = _script_source()
    viewer_key_js = """(event) => {
        const tag = event.target?.tagName?.toLowerCase();
        if (event.repeat || event.isComposing || event.keyCode === 229 ||
            event.ctrlKey || event.altKey || event.metaKey ||
            ['input','textarea','select'].includes(tag) || event.target?.isContentEditable) return;
        const key = event.key.toLowerCase();
        if (!['arrowleft','arrowright','pageup','pagedown','i','tab','escape'].includes(key)) return;
        event.preventDefault(); event.stopPropagation(); emit(key);
    }"""

    with playwright_sync.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception:
            pytest.skip('Playwright Chromium is unavailable')
        try:
            context = browser.new_context()
            def route(request):
                if request.request.url == 'http://127.0.0.1/fixture':
                    request.fulfill(content_type='text/html', body='<!doctype html><html><body></body></html>')
                else:
                    request.abort()
            context.route('**/*', route)
            page = context.new_page()
            page.goto('http://127.0.0.1/fixture')
            page.set_content('''
            <div class="pv-shell">
              <header class="pv-header">
                <button id="header-btn" type="button">設定</button>
                <input id="search-input" type="text" />
              </header>
              <main id="learning-root" class="pv-learning" tabindex="0"
                    data-pv-learning-shortcuts="true" data-active="true"
                    data-review-open="false" data-summary-open="false"
                    data-generation="1" data-work-id="1001">
                <button id="learning-btn" type="button">いいね</button>
              </main>
              <div id="viewer-root" class="pv-viewer pv-viewer-overlay hidden" tabindex="-1"
                   data-pv-viewer-shortcuts="true" aria-hidden="true" data-viewer-pending="false">
                <button id="viewer-btn" type="button">閉じる</button>
              </div>
              <div id="author-overlay" class="pv-viewer pv-viewer-overlay hidden"
                   data-testid="author-browse-overlay"></div>
              <div id="modal-dialog" class="q-dialog q-dialog--modal" style="display:none">
                <div class="q-dialog__inner"><button id="dialog-btn" type="button">OK</button></div>
              </div>
            </div>
            ''')
            page.add_script_tag(content=script)
            result = page.evaluate('''({viewerKeyJs, learningKeyJs}) => {
                const headerBtn = document.getElementById('header-btn');
                const searchInput = document.getElementById('search-input');
                const learningRoot = document.getElementById('learning-root');
                const learningBtn = document.getElementById('learning-btn');
                const viewerRoot = document.getElementById('viewer-root');
                const viewerBtn = document.getElementById('viewer-btn');
                const authorOverlay = document.getElementById('author-overlay');
                const modalDialog = document.getElementById('modal-dialog');

                const viewerEvents = [];
                const learningEvents = [];
                const bind = (code, sink) => new Function('emit', 'return (' + code + ')')(p => sink.push(p));
                viewerRoot.addEventListener('keydown', bind(viewerKeyJs, viewerEvents));
                learningRoot.addEventListener('keydown', bind(learningKeyJs, learningEvents));

                const press = (target, key, opts = {}) => {
                    target.dispatchEvent(new KeyboardEvent('keydown', {
                        key, bubbles: true, cancelable: true, ...opts,
                    }));
                };

                // 1) 学習タブアクティブ + ヘッダーへフォーカス外れ -> 判定・Undo・概要Esc が効く
                headerBtn.focus();
                press(headerBtn, 'ArrowRight');
                press(headerBtn, 'w');
                press(headerBtn, '1');
                press(document.body, 'z', {ctrlKey: true});
                press(headerBtn, 'z', {metaKey: true});
                press(headerBtn, 'z', {metaKey: true, shiftKey: true});
                press(headerBtn, 'w', {metaKey: true});
                learningRoot.setAttribute('data-summary-open', 'true');
                press(headerBtn, 'Escape');
                learningRoot.setAttribute('data-summary-open', 'false');
                const afterLearningOutside = learningEvents.map(e => e.choice || e.action);

                // 2) 学習タブ内部フォーカス時 -> 二重発火しない（1回だけ）
                learningEvents.length = 0;
                learningBtn.focus();
                press(learningBtn, 'ArrowLeft');
                press(learningBtn, 'z', {metaKey: true});
                press(learningBtn, 'z', {metaKey: true, altKey: true});
                const learningInside = learningEvents.map(e => e.choice || e.action);

                // 3) 入力欄フォーカス時 -> 学習タブへ飛ばない
                learningEvents.length = 0;
                searchInput.focus();
                press(searchInput, 'a');
                press(searchInput, 'ArrowRight');
                press(searchInput, 'z', {metaKey: true});
                const learningOnInputCount = learningEvents.length;

                // 4) モーダルダイアログ表示中 -> 学習タブへ飛ばない
                modalDialog.style.display = 'block';
                headerBtn.focus();
                press(headerBtn, 'ArrowRight');
                const learningDuringModalCount = learningEvents.length;
                modalDialog.style.display = 'none';

                // 5) 作者ブラウザ表示中 -> 背後の学習タブへ飛ばない
                authorOverlay.classList.remove('hidden');
                headerBtn.focus();
                press(headerBtn, 'ArrowRight');
                const learningDuringAuthorCount = learningEvents.length;
                authorOverlay.classList.add('hidden');

                // 6) 画集ビューア表示中 + フォーカス外れ -> ビューアへ届き、学習タブへは飛ばない
                viewerRoot.classList.remove('hidden');
                viewerRoot.setAttribute('aria-hidden', 'false');
                headerBtn.focus();
                press(headerBtn, 'ArrowRight');
                press(headerBtn, 'ArrowLeft');
                press(document.body, 'PageDown');
                press(document.body, 'PageUp');
                press(headerBtn, 'i');
                press(headerBtn, 'Tab');
                press(headerBtn, 'Escape');
                // ビューア表示中に学習キー 'w' を押しても背後の学習タブへは飛ばない
                press(headerBtn, 'w');
                const viewerOutsideKeys = [...viewerEvents];
                const learningDuringViewerCount = learningEvents.length;

                // 7) ビューア内部フォーカス時 -> 二重発火しない（1回だけ）
                viewerEvents.length = 0;
                viewerBtn.focus();
                press(viewerBtn, 'ArrowRight');
                const viewerInsideCount = viewerEvents.length;

                // 8) ビューア表示中でもモーダルダイアログ表示中・入力欄フォーカス中は飛ばない
                viewerEvents.length = 0;
                searchInput.focus();
                press(searchInput, 'ArrowRight');
                modalDialog.style.display = 'block';
                headerBtn.focus();
                press(headerBtn, 'Escape');
                const viewerGuardedCount = viewerEvents.length;
                modalDialog.style.display = 'none';

                // 9) 読み込み待ち中ビューアに対する Escape がフォーカス外れでも届くこと
                viewerRoot.classList.add('hidden');
                viewerRoot.setAttribute('aria-hidden', 'true');
                viewerRoot.setAttribute('data-viewer-pending', 'true');
                viewerEvents.length = 0;
                headerBtn.focus();
                press(headerBtn, 'Escape');
                const viewerPendingEscapeKeys = [...viewerEvents];
                viewerRoot.setAttribute('data-viewer-pending', 'false');

                // 10) 学習タブ非アクティブ時は飛ばない
                learningRoot.setAttribute('data-active', 'false');
                learningEvents.length = 0;
                headerBtn.focus();
                press(headerBtn, 'ArrowRight');
                const learningInactiveCount = learningEvents.length;

                return {
                    afterLearningOutside,
                    learningInside,
                    learningOnInputCount,
                    learningDuringModalCount,
                    learningDuringAuthorCount,
                    viewerOutsideKeys,
                    learningDuringViewerCount,
                    viewerInsideCount,
                    viewerGuardedCount,
                    viewerPendingEscapeKeys,
                    learningInactiveCount,
                };
            }''', {'viewerKeyJs': viewer_key_js, 'learningKeyJs': LearningView._key_js()})
        finally:
            browser.close()

    assert result == {
        'afterLearningOutside': ['like', 'superLike', 'skip', 'undo', 'undo', 'summary-close'],
        'learningInside': ['skip', 'undo'],
        'learningOnInputCount': 0,
        'learningDuringModalCount': 0,
        'learningDuringAuthorCount': 0,
        'viewerOutsideKeys': ['arrowright', 'arrowleft', 'pagedown', 'pageup', 'i', 'tab', 'escape'],
        'learningDuringViewerCount': 0,
        'viewerInsideCount': 1,
        'viewerGuardedCount': 0,
        'viewerPendingEscapeKeys': ['escape'],
        'learningInactiveCount': 0,
    }
