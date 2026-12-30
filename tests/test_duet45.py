"""PR45. Exercise the card grid, page writer and novel lookup with synthetic input."""
import hashlib
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_downloads import ManagedDownloadError
from pixivvault_nicegui.managed_novel_jobs import ManagedNovelError, PinnedNovelSource
from pixivvault_nicegui.ui.card_grid import CardGrid
from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
from test_author_storage_20261219 import open_writer, png, record
from test_q07_novel_retry import Reader
from test_uiux_h3_h4_fold_20261230 import _resolve, ui_page


@pytest.mark.asyncio
async def test_novel_lookup_after_256_selections():
    reader = Reader()
    source = PinnedNovelSource(reader, {str(i): '23' for i in range(1, 257)})

    async def read(_reader, operation, *args, **kwargs):
        return operation(*args)

    services = SimpleNamespace(novel_jobs=SimpleNamespace(current=lambda *a, **kw: None),
                               novel_fixture_source=source, closing=False, live_client=reader,
                               _run_save_read=read)
    client = Client(ui.page('/_duet45_novel'))
    with client:
        view = NovelDownloadView(services, navigate=lambda _: None)
        try:
            view.author_input.set_value('23')
            for wid in ('1', '257', '258'):
                view.change_work_id(wid)
                assert await view.lookup(), (wid, view.notice.text, reader.calls)
                assert view.selection.intent.work_id == wid
            assert reader.calls == ['1', '257', '258']
            assert len(source.authors) == 256
            assert '1' in source.authors and '2' not in source.authors
            with pytest.raises(ManagedNovelError):
                source.select('258', '24')
            # A queued request retains its own author pin even after eviction.
            assert source.fetch_selected('2', '23')['id'] == '2'
            reader.wrong = True
            with pytest.raises(ManagedNovelError):
                source.fetch_selected('2', '23')
        finally:
            view.close()
            client.delete()


@pytest.mark.parametrize('layout', ['history', 'bookmark', 'library-page', 'library-author', 'ranking'])
def test_scrolled_thumbnail_feedback(ui_page, layout):
    page, pending, expect = ui_page
    # Use the server component's actual slot placement, including history's
    # separate scroll container. All media requests are intercepted by ui_page.
    client = Client(ui.page('/_duet45_' + layout))
    try:
        with client, ui.column() as panel:
            classes = ('column pv-tone-b-history-list pv-tone-b-list gap-2'
                       if layout == 'history' else 'pv-gallery-scroll')
            with ui.element('div').classes(classes) as scroll:
                grid = CardGrid(lambda _: None)
            slot = next(e for e in client.elements.values() if e.html_id == grid.props['progress_slot'])
            assert slot.parent_slot.parent in (panel, scroll)
            outside = slot.parent_slot.parent is panel
            slot_classes = ' '.join(slot.classes)
            if outside:
                assert panel.default_slot.children.index(slot) + 1 == panel.default_slot.children.index(scroll)
    finally:
        client.delete()

    page.evaluate("""([layout, classes, outside, slotClasses]) => {
        window.path_prefix = '';
        window.props = Vue.reactive({
            layout: layout === 'ranking' ? undefined : layout,
            cards: Array.from({length: 64}, (_, i) => ({
                work_id: String(i), artwork_id: String(i), menu: [], count: null,
                saved_thumb: layout.startsWith('library'), rank: '#' + i,
                title: '作品 ' + i, author: '合成', src: '/media/ok' + i,
            })),
            grid_active: true, render_epoch: 1, retry_epoch: 0, progress_slot: 'progress-slot',
        });
        const app = Vue.createApp({render: () => {
            const slot = Vue.h('div', {id:'progress-slot', class:slotClasses});
            const grid = Vue.h(CardGrid, {...props, class:'pv-grid',
                style:'grid-template-columns:repeat(4,1fr)'});
            const scroll = Vue.h('div', {id:'scroll', class:classes,
                style:'flex:1 1 0; min-height:0; width:100%'}, outside ? [grid] : [slot, grid]);
            return Vue.h('div', {class:'column no-wrap', style:'width:900px;height:520px'},
                outside ? [slot, scroll] : [scroll]);
        }});
        app.use(Quasar);
        app.mount('#app');
        document.querySelector('#scroll').scrollTop = 1000;
    }""", [layout, classes, outside, slot_classes])
    scroll = page.locator('#scroll')
    assert scroll.evaluate('el => el.scrollTop') == 1000
    if layout != 'history':
        expect(scroll).to_have_css('overflow-anchor', 'none')
    cards = page.locator('.pv-card')
    expect(cards.nth(20).locator('img')).to_have_js_property('naturalWidth', 160)
    banner = page.locator('.pv-image-progress')
    failure = page.locator('.pv-image-progress-failed')
    progress = page.get_by_role('progressbar')
    samples = {}

    def measure(stage):
        samples[stage] = page.evaluate("""() => {
            const s = document.querySelector('#scroll').getBoundingClientRect();
            const cards = [...document.querySelectorAll('.pv-card')].map(c => c.getBoundingClientRect());
            const b = document.querySelector('.pv-image-progress')?.getBoundingClientRect();
            const overlap = b ? cards.filter(c => Math.max(c.top, s.top, b.top) <
                Math.min(c.bottom, s.bottom, b.bottom) && c.left < b.right && c.right > b.left).length : 0;
            return {y:cards[20].top, visible:cards[20].top >= s.top && cards[20].top < s.bottom,
                    overlap, gap:b ? s.top - b.bottom : null};
        }""")

    measure('initial')
    page.evaluate("props.cards[20].src = '/media/fail'")
    _resolve(page, pending, 'fail', 503)
    expect(failure).to_contain_text('1 件失敗')
    expect(progress).to_be_hidden()
    measure('failed')
    page.evaluate("props.cards[21].src = '/media/slow'")
    expect(progress).to_be_visible()
    expect(failure).to_be_visible()
    measure('mixed')
    _resolve(page, pending, 'slow')
    expect(progress).to_be_hidden()
    expect(failure).to_be_visible()
    measure('settled')
    page.evaluate('props.retry_epoch++')
    expect(failure).to_be_hidden()
    measure('retrying')
    _resolve(page, pending, 'fail')
    expect(cards.nth(20).locator('img')).to_have_js_property('naturalWidth', 160)
    expect(banner).to_be_hidden()
    measure('retried')
    print(layout, samples)
    ys = [m['y'] for m in samples.values()]
    assert max(ys) - min(ys) <= 2, samples
    assert all(m['visible'] and m['overlap'] == 0 for m in samples.values()), samples
    assert all(m['gap'] is None or m['gap'] >= 8 for m in samples.values()), samples
    page.evaluate('props.cards = []')
    expect(page.locator('#progress-slot')).to_be_hidden()


def test_single_page_corrects_original_suffix_and_reuses_verified_bytes(tmp_path):
    writer = open_writer(tmp_path, settings={'use_work_folder': '1'})
    writer.client.get_artwork_original_pages = lambda _: ['https://i.pximg.net/123_p0.jpg',
                                                         'https://i.pximg.net/123_p1.jpg']
    try:
        saved = writer.save_viewer_page('123', 1, 2, '456', record)
        proof = json.loads((writer.root / saved.relative_receipt).read_bytes())
        assert proof['original_name'] == '123_p1.png'
        assert proof['file']['name'] == 'page-2.png'
        assert proof['file']['sha256'] == hashlib.sha256(png()).hexdigest()
        with ZipFile(tmp_path / 'tester(456).zip') as archive:
            assert archive.read('synthetic title(123)/123_p1.png') == png()
        assert writer.save_viewer_page('123', 1, 2, '456', record).reused
        assert writer.client.count == 1
    finally:
        writer.close()


def test_single_page_rejects_invalid_image_before_publication(tmp_path):
    writer = open_writer(tmp_path)
    writer.client.get_artwork_original_pages = lambda _: ['https://i.pximg.net/123_p0.jpg',
                                                         'https://i.pximg.net/123_p1.jpg']
    writer.client.payload = png()[:24]
    try:
        with pytest.raises(ManagedDownloadError):
            writer.save_viewer_page('123', 1, 2, '456', record)
        assert writer.client.count == 1
        assert not (tmp_path / 'tester(456).zip').exists()
        assert not (writer.root / 'viewer-pages/work-123-page-2').exists()
    finally:
        writer.close()
