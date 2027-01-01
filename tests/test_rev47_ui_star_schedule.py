"""Offline regressions for the displayed author, schedule, and learning layout."""
import ast
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.managed_scheduler import ManagedScheduler
from pixivvault_nicegui.ui import learning_view
from test_w_dl_screen_20261118 import make, finish, author_rows
from test_w_account_separation_20261119 import resources, stars, switch
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView


@pytest.mark.asyncio
async def test_mirrored_follow_star_saves_from_details(tmp_path):
    services, client, view = make(tmp_path, author_rows(3))
    try:
        await view.reload()
        assert view.open_details()
        managed = view.managed
        uid = '1002'
        await managed._toggle_author_favorite(uid, managed.epoch, managed.follow_render_generation)
        assert services.favourites[uid] is True
        assert next(a for a in managed.follow_authors if a.user_id == uid).is_favorite is True
        assert next(a for a in view.authors if a['user_id'] == uid)['is_favorite'] is True
    finally:
        finish(services, client)


def test_mirrored_star_uses_account_scoped_real_ledger(tmp_path):
    with resources(tmp_path) as (_, store, _, reader, services):
        store.sync(reader)
        rows = list(ApplicationServices.unified_download_authors(services))
        view = SimpleNamespace(authors=rows, services=services, closed=False, favorite_only=False,
            set_notice=lambda text: None, _update_row=lambda uid: None, _render_favorite_card=lambda: None)
        view.toggle_favorite = lambda uid, **kw: UnifiedDownloadView.toggle_favorite(view, uid, **kw)
        from pixivvault_nicegui.author_download import AuthorTarget
        author = AuthorTarget('1002', 'author', 'follow', is_favorite=False, account_id='55')
        assert UnifiedDownloadView._save_mirrored_favorite(view, author)
        assert stars(store, '55') == ('1002',)
        switch(store, reader)
        stale = AuthorTarget('1001', 'author', 'follow', is_favorite=False, account_id='55')
        assert not UnifiedDownloadView._save_mirrored_favorite(view, stale)
        assert stars(store, '99') == ()


def test_schedule_interval_round_trip_keeps_anchor(tmp_path):
    ledger = ManagedScheduler(tmp_path)
    try:
        start = datetime(2026, 12, 21, 17, 59, tzinfo=timezone.utc)
        ledger._db.execute('UPDATE schedule SET next_due_utc=? WHERE id=1',
                           ((start + timedelta(hours=24)).isoformat(),))
        first = ledger.snapshot()
        changed = ledger.configure(interval_hours=12, startup_check=False,
            expected_revision=first.revision, now=start + timedelta(hours=2), account_id=None)
        restored = ledger.configure(interval_hours=24, startup_check=False,
            expected_revision=changed.revision, now=start + timedelta(hours=3), account_id=None)
        assert datetime.fromisoformat(restored.next_due_utc) == datetime.fromisoformat(first.next_due_utc)
    finally:
        ledger.close()


def test_learning_rail_transition_remeasures_real_script():
    from playwright.sync_api import sync_playwright
    source = (subprocess.check_output(['git', 'show', '01accea2:src/pixivvault_nicegui/ui/learning_view.py']).decode('utf-8')
              if os.environ.get('PV_TEST_BASELINE') else Path(learning_view.__file__).read_text(encoding='utf-8'))
    tree = ast.parse(source)
    expression = next(node for node in ast.walk(tree) if isinstance(node, ast.JoinedStr)
                      and '__pvSummaryResize=resize' in ast.get_source_segment(source, node))
    stub = SimpleNamespace(root=SimpleNamespace(html_id='root'), picture=SimpleNamespace(html_id='picture'))
    script = eval(compile(ast.Expression(expression), '<learning resize>', 'eval'), {'self': stub})
    if os.environ.get('PV_TEST_BASELINE'):
        assert "attributeFilter:['data-stage']}" in script
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--disable-background-networking',
            '--host-resolver-rules=MAP * ~NOTFOUND'])
        try:
            page = browser.new_page(viewport={'width': 2000, 'height': 1125})
            page.route('**/*', lambda route: route.abort())
            from pixivvault_nicegui.ui.theme import CSS
            page.set_content('''<div id="root" class="pv-learning pv-tone-learning" data-active="true" style="height:800px;width:1500px;display:block">
                <div class="pv-trend-layout" data-mode="band" data-stage="art">
                <div class="pv-trend-main"><div class="pv-learning-art-stage"><div class="pv-learning-art-frame"><div id="picture" class="pv-view-art"></div></div></div></div><div class="pv-trend-side">
                <div class="pv-trend-viewport"></div></div></div></div>''')
            page.add_style_tag(content=CSS)
            page.evaluate('''() => { window.requestAnimationFrame = cb => cb();
                window.ResizeObserver = class { observe() {} disconnect() {} };
                window.__mutationObservers = [];
                window.MutationObserver = class {
                  constructor(cb) { this.cb = cb; window.__mutationObservers.push(this); }
                  observe(node, options) { this.node = node; this.options = options; }
                  disconnect() {}
                }; }''')
            page.evaluate('() => {' + script + '}')
            assert page.locator('.pv-trend-layout').evaluate(
                "e => e.style.getPropertyValue('--pv-learning-stage-height')") == ''
            page.evaluate('''() => { const node = document.querySelector('.pv-trend-layout');
                node.dataset.mode='rail';
                for (const observer of window.__mutationObservers)
                  if (observer.node === node && observer.options.attributeFilter.includes('data-mode')) observer.cb(); }''')
            assert page.locator('.pv-trend-layout').evaluate(
                "e => parseInt(e.style.getPropertyValue('--pv-learning-stage-height'))") >= 700
            assert page.locator('.pv-learning-art-stage').bounding_box()['height'] >= 700
            page.evaluate("document.getElementById('root').style.height='0px'; document.getElementById('root').__pvSummaryResize()")
            assert page.locator('.pv-trend-layout').evaluate(
                "e => parseInt(e.style.getPropertyValue('--pv-learning-stage-height'))") >= 700
            page.evaluate("document.getElementById('root').style.height='900px'")
            page.evaluate('() => {' + script + '}')
            assert page.locator('.pv-learning-art-stage').bounding_box()['height'] >= 800
        finally:
            browser.close()
