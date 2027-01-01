import asyncio

import pytest
from nicegui import ui

from pixivvault_nicegui import unified_download_state as download_state
from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView
from pixivvault_nicegui.ui.unified_download_view import CSS as DOWNLOAD_CSS
from test_failed_retry_tooltip import tips
from test_image_loading_browser import ORIGIN, image_page
from test_q07_novel_retry import create
from test_w_dl_screen_20261118 import ACCOUNT, by_testid, finish, make


def click_handler(element):
    return next(event.handler for event in element._event_listeners.values()
                if event.type == 'click' and event.handler is not None)


def stopped_run(ledger, author_id):
    handle = ledger.begin_run('authors', 'manual', 'both', (author_id,), account_id=ACCOUNT)
    ledger.set_run_state(handle, 'stopped')
    return handle.run_id


@pytest.mark.parametrize('outcome', ['cancel', 'dismiss', 'confirm', 'replaced', 'owner-changed'])
async def test_discard_click_confirms_the_displayed_owned_run(tmp_path, monkeypatch, outcome):
    services, client, view = make(tmp_path)
    ledger = services.batch_run_ledger
    calls = []
    discard = services.discard_batch_run

    def record_discard(handle):
        calls.append(handle)
        return discard(handle)

    monkeypatch.setattr(services, 'discard_batch_run', record_discard)
    task = None
    try:
        run_id = stopped_run(ledger, '41')
        view.refresh_resumable()
        offered = view.resumable
        assert offered.run_id == run_id and view.discard_button.visible
        with client:
            task = asyncio.create_task(click_handler(view.discard_button)(None))
            await asyncio.sleep(0)
            dialogs = [node for node in client.elements.values()
                       if isinstance(node, ui.dialog) and node.value]
            assert len(dialogs) == 1, 'Clicking 破棄 must open confirmation before touching the run'
            dialog = dialogs[0]
            assert not calls and ledger.resumable_run(account_id=ACCOUNT).run_id == run_id
            assert any('残りを再開できなくなります' in node.text
                       for node in dialog.descendants() if isinstance(node, ui.label))
            buttons = {node.text: node for node in dialog.descendants() if isinstance(node, ui.button)}
            assert buttons['キャンセル'].props.get('autofocus')
            assert not buttons['破棄'].props.get('autofocus')

            expected_run = run_id
            if outcome == 'replaced':
                expected_run = stopped_run(ledger, '42')
                view.refresh_resumable()
            elif outcome == 'owner-changed':
                services.live_client._verified_identity = '99'
                assert view._run_view_account() == '99'
            elif outcome == 'confirm':
                view.refresh_resumable()  # A fresh ledger read returns an equivalent offer.
                assert view.resumable is not offered and view.resumable.handle == offered.handle

            if outcome == 'dismiss':
                dialog.close()
            else:
                button = buttons['キャンセル' if outcome == 'cancel' else '破棄']
                click_handler(button)(None)
            await task

        remaining = ledger.resumable_run(account_id=ACCOUNT)
        if outcome == 'confirm':
            assert calls == [offered.handle]
            assert remaining is None and not view.resume_button.visible
        else:
            assert calls == []
            assert remaining.run_id == expected_run
    finally:
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finish(services, client)


@pytest.fixture
def rendered_bar(tmp_path):
    async def rendered_bar():
        services, client, view = make(tmp_path)
        try:
            view.progress = download_state.RunProgress(('41', '42'))
            frames = []
            for state, completed in [('running', 0), ('paused', 0), ('running', 0), ('running', 1)]:
                view.run_state = view.band_state = state
                view.progress.done = completed
                view._render_band()
                frames.append(dict(view.bar.props))
            return frames, list(view.bar.classes), view.bar_fill.style['width']
        finally:
            finish(services, client)

    return asyncio.run(rendered_bar())


@pytest.mark.parametrize(('appearance', 'check'), [('light', 'fill'), ('dark', 'fill'), ('light', 'motion')])
def test_download_bar_renders_theme_fill_and_pause(rendered_bar, image_page, appearance, check):
    frames, classes, determinate_width = rendered_bar
    page, _, expect = image_page
    page.add_style_tag(content=DOWNLOAD_CSS)
    page.evaluate('''({appearance, classes}) => {
        document.body.classList.add('body--' + appearance);
        document.querySelector('#app').innerHTML = '<div id="bar"><div></div></div><div id="token"></div>';
        document.querySelector('#bar').classList.add(...classes);
        document.querySelector('#token').style.backgroundColor = 'var(--pv-download-accent-text)';
    }''', {'appearance': appearance, 'classes': classes})
    fill = page.locator('#bar > div')
    token_color = page.locator('#token').evaluate('(node) => getComputedStyle(node).backgroundColor')
    for props, play_state in zip(frames[:3], ['running', 'paused', 'running'], strict=True):
        page.locator('#bar').evaluate('''(node, props) => {
            for (const [name, value] of Object.entries(props)) {
                if (name.startsWith('data-')) node.setAttribute(name, value);
            }
        }''', props)
        assert props['data-mode'] == 'indeterminate'
        if check == 'motion':
            expect(fill).to_have_css('animation-play-state', play_state, timeout=1000)
        else:
            expect(fill).to_have_css('background-color', token_color, timeout=1000)
    assert frames[-1]['data-mode'] == 'determinate'
    assert determinate_width == '50%'


def test_author_profile_click_hit_area_keeps_navigation_inside_link(image_page):
    page, _, expect = image_page
    page.context.route(ORIGIN + '/profile/*', lambda route: route.fulfill(body='Synthetic author profile'))
    page.evaluate('''origin => {
        window.path_prefix = '';
        window.cardEvents = [];
        Vue.createApp({render: () => Vue.h('div', {class:'pv-library'}, [Vue.h(CardGrid, {
            class:'pv-grid', layout:'library-author', grid_active:true, render_epoch:1,
            cards:['41', '42'].map(id => ({work_id:id, title:id, open_without_image:true,
                profile:origin + '/profile/' + id})),
            onCardAction:event => cardEvents.push([event.work_id, event.action]),
        })])}).use(Quasar).mount('#app');
    }''', ORIGIN)
    cards = page.locator('.pv-library-author-card')
    link = cards.nth(0).get_by_test_id('library-author-profile')
    expect(link).to_be_visible()
    bounds = link.bounding_box()
    card_bounds = cards.nth(0).bounding_box()
    assert (bounds['width'], bounds['height']) == (22, 22)
    # The card has a 1px border outside the link's 10px offset.
    assert bounds['y'] - card_bounds['y'] == 11
    assert card_bounds['x'] + card_bounds['width'] - bounds['x'] - bounds['width'] == 11
    center_x, center_y = bounds['x'] + 11, bounds['y'] + 11
    points = [(center_x, center_y), (center_x - 13, center_y), (center_x + 13, center_y),
              (center_x, center_y - 13), (center_x, center_y + 13)]
    for x, y in points:
        assert page.evaluate('''([x, y]) => document.elementFromPoint(x, y)
            .closest('[data-testid=library-author-profile]')?.dataset.testid''', [x, y]) == 'library-author-profile'
        with page.expect_popup() as opened:
            page.mouse.click(x, y)
        popup = opened.value
        popup.wait_for_url(ORIGIN + '/profile/41')
        popup.close()
        assert page.evaluate('cardEvents') == []

    page.mouse.click(center_x - 16, center_y)
    cards.nth(1).get_by_test_id('library-author-open').click(position={'x': 20, 'y': 20})
    assert page.evaluate('cardEvents') == [['41', 'open'], ['42', 'open']]


async def test_legacy_failed_row_delete_has_matching_tooltip_and_accessible_name(tmp_path, nicegui_unit_client):
    service, _, _ = create(tmp_path)
    try:
        with nicegui_unit_client:
            view = FailedRecordsView(service)
            try:
                await view._refresh(view.state.begin_refresh())
                (remove,) = by_testid(nicegui_unit_client)['failed-row-delete']
                assert (remove.props['aria-label'], [tip.text for tip in tips(view, remove)]) == (
                    '一覧から削除', ['一覧から削除'])
            finally:
                view.close()
    finally:
        service.close()
