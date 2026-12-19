"""Offline regressions through the viewer, ranking and batch entry points."""
import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from nicegui import Client, ui
import pytest

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import VaultResponse
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
from pixivvault_nicegui.recommendation_media import RecommendationSelection
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.recommendation_viewer import RecommendationViewer
from pixivvault_nicegui.viewer_metadata import ViewerRead
from test_borrow_viewer_stage2 import FakeVault, WORK, AUTHOR, CDN
from test_legacy_failed_retry_parity import isolated_service
from test_premium_borrow_routes import Premium, transport
from test_ranking_ui import setup


def fail(code):
    def reject(*args, **kwargs):
        raise VaultError(code)
    return reject


@contextmanager
def opened(restriction=0, count=1, code='public-illust-unavailable'):
    services = ApplicationServices(1)
    vault = services.external_vault = FakeVault()
    vault.public_illust = vault.illust_detail = fail(code)
    own = []
    services.live_client = SimpleNamespace(
        get_artwork_pages=lambda wid: own.append(wid) or (CDN + 'page.jpg',),
        require_identity=lambda: '11',
        get_artwork_metadata_raw=lambda wid, aid: own.append('detail') or dict(
            id=wid, userId=aid, description='Recovered'))
    services._public_images = SimpleNamespace(close=lambda: None)
    client = Client(ui.page('/_uc_recovery'))
    try:
        with client:
            viewer = RecommendationViewer(services, ui.column(), on_close=lambda: None)
            art = Artwork(WORK, 'sample', 'artist', author_id=AUTHOR, x_restrict=restriction, page_count=count)
            viewer.show(RecommendationSelection(art, None), card_size='large')
            try:
                yield viewer, vault, own
            finally:
                viewer.close()
    finally:
        client.delete()
        services.external_vault = services.live_client = None
        services.close()


def click(button, token=None):
    event = SimpleNamespace(args=token or button.props['data-recovery'])
    listener = next(x for x in button._event_listeners.values() if x.type == 'click')
    return listener.handler(event)


@pytest.mark.asyncio
@pytest.mark.parametrize('restriction,count,code', [
    (0, 1, 'invalid-response'), (0, 1, 'public-illust-unavailable'),
    (0, 2, 'public-illust-unavailable'), (1, 1, 'viewer-work-unavailable'),
    (2, 1, 'premium-read-rejected')])
async def test_own_choice_reopens_pages_once(restriction, count, code):
    with opened(restriction, count, code) as (viewer, vault, own):
        await viewer._stage2_task
        row, retry, use_own, link = viewer.viewer.page_recovery
        assert not own and row.visible and retry.visible and use_own.visible
        assert code not in viewer.image_status.text
        assert link.props['href'].endswith('/artworks/' + WORK)
        click(use_own)
        click(use_own)
        await viewer._stage2_task
        assert own == [WORK] and not row.visible
        assert viewer._stage2_pin is not None and viewer._image_url
        assert viewer._viewer_state.selected_id == WORK


@pytest.mark.asyncio
async def test_retry_rejects_old_token_and_preserves_image_on_detail_failure():
    with opened(0, 2) as (viewer, vault, own):
        await viewer._stage2_task
        _, retry, use_own, _ = viewer.viewer.page_recovery
        token = use_own.props['data-recovery']
        vault.public_illust = lambda wid, pages=False: (
            FakeVault.public_illust(vault, wid, pages=True) if pages else fail('invalid-response')())
        click(retry)
        click(use_own, token)
        await viewer._stage2_task
        pin, image = viewer._stage2_pin, viewer._image_url
        assert pin and image and own == []
        viewer.toggle_details()
        await viewer._stage2_detail_task
        row, _, own_detail, _ = viewer.viewer.detail_recovery
        assert row.visible and own_detail.visible and own == []
        click(own_detail)
        await viewer._stage2_detail_task
        assert viewer.description.text == 'Recovered' and own == ['detail']
        assert viewer._stage2_pin is pin and viewer._image_url == image and not row.visible


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['stopped', 'unavailable', 'closed', 'changed'])
async def test_refuse_stale_or_stopped_choice(state):
    with opened() as (viewer, vault, own):
        await viewer._stage2_task
        _, _, button, _ = viewer.viewer.page_recovery
        if state == 'closed':
            viewer.close_viewer()
        elif state == 'changed':
            viewer._viewer_reader()._auth_epoch = 3
        else:
            vault.transport = SimpleNamespace(inspect_network_stop=lambda: {'state': state})
        click(button)
        if viewer._stage2_task:
            await viewer._stage2_task
            assert not button.visible
        assert own == []


@pytest.mark.parametrize('check', ['work-id', 'author-id', 'page-count', 'page-shape',
                                   'page-url', 'duplicate-page'])
def test_invalid_check_does_not_log_values(check, caplog):
    vault = FakeVault()
    raw = dict(id=WORK, userId=AUTHOR, pageCount=2)
    rows = FakeVault.public_illust(vault, WORK, pages=True)
    if check == 'work-id':
        raw['id'] = '87654'
    elif check == 'author-id':
        raw['userId'] = '87654'
    elif check == 'page-count':
        rows.pop()
    elif check == 'page-shape':
        rows[1] = {}
    elif check == 'page-url':
        rows[1]['urls']['regular'] = 'private-value'
    else:
        rows[1] = rows[0]
    vault.public_illust = lambda wid, pages=False: rows if pages else raw
    with pytest.raises(BorrowedReadUnavailable):
        ViewerRead(vault, None, WORK, AUTHOR, restriction=0).prepare_pages(0)
    assert json.loads(caplog.records[-1].message)['check'] == check
    assert '87654' not in caplog.text and 'private-value' not in caplog.text and CDN not in caplog.text


def test_public_optional_error_and_preview_only_detail():
    vault = FakeVault()
    packets = iter([{'body': dict(illustId=WORK, userId=AUTHOR, pageCount=1, urls={'small': CDN+'t.jpg'})},
                    {'body': [{'urls': {'regular': CDN+'p.jpg'}}], 'error': False}])
    def read(wid, pages=False):
        return transport(lambda *a, **kw: VaultResponse(200, next(packets))).public_illust(wid, pages=pages)
    vault.public_illust = read
    assert ViewerRead(vault, None, WORK, AUTHOR, restriction=0).prepare_pages(0) == (CDN+'p.jpg',)
    for flag in ('false', [], 1):
        with pytest.raises(VaultError, match='invalid-response'):
            transport(lambda *a, **kw: VaultResponse(200, {'body': {}, 'error': flag})).public_illust(WORK)


@pytest.mark.asyncio
async def test_ranking_choice_restarts_current_query_at_first_page():
    services, reader, _ = setup()
    services.ranking_source.vault = Premium('token-unavailable')
    client = Client(ui.page('/_uc_rank'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert reader.calls == [] and view._own_controls.visible
            button = view._own_controls.default_slot.children[-1]
            listener = next(x for x in button._event_listeners.values() if x.type == 'click')
            await listener.handler()
            await listener.handler()
            assert view.page.route == 'own-once' and view.page.page == 1
            assert [call[0] for call in reader.calls] == ['identity', 'ranking']
            assert not view._own_controls.visible
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['novel', 'illust', 'both'])
async def test_selected_bookmarks_reach_saved_media(tmp_path, monkeypatch, target):
    if target == 'both':
        services = native_media(tmp_path)
    else:
        services, _, _, _ = isolated_service(tmp_path, [])
    engine = services.enable_batch_runs(tmp_path / 'runs')
    reader = services.live_client
    original = reader._json
    requested = []

    def respond(kind, url, **kwargs):
        if kind != 'bookmarks':
            return original(kind, url, **kwargs)
        query = parse_qs(urlsplit(url).query)
        assert query['rest'] == ['hide']
        if query['offset'] != ['0']:
            return {'works': []}
        novels = '/novels/' in url
        requested.append('novel' if novels else 'illust')
        row = dict(id='123', userId='91', title='Synthetic', userName='Synthetic')
        return {'works': [row] if novels else [
            dict(row, illustType='ugoira'), dict(row, id='206', illustType=0, url=CDN+'preview.png')]}

    monkeypatch.setattr(reader, '_json', respond)
    try:
        before = services.bookmark_snapshot_token()
        handle = await services.start_bookmark_run(('hide',), target_type=target, expected_account='99')
        assert await asyncio.to_thread(engine.join, 30, handle=handle)
        run = engine.ledger.run(handle.run_id)
        assert run.state == 'done', run.error_code
        assert requested == (['illust', 'novel'] if target == 'both' else [target])
        items = engine.ledger.items(handle.run_id)
        assert items and all(item.state == 'done' for item in items), items
        assert bool(services.novel_jobs.current('123', 'TXT')) == (target != 'illust')
        assert bool(services.ugoira.current('123', 'frames')) == (target != 'novel')
        assert bool(services.managed_downloads.verified_saved_receipt('206')) == (target != 'novel')
        if target == 'both':
            saved = tmp_path / 'storage' / '☆ブックマーク(99)'
            novel, = saved.glob('*Novel 123(123).txt')
            assert 'Synthetic offline text' in novel.read_text(encoding='utf-8-sig')
            metadata, = saved.glob('*_ugoira_meta(123).json')
            frames = json.loads(metadata.read_bytes())['frames']
            assert [f['delay'] for f in frames] == [40, 90, 170]
            for f in frames:
                frame, = saved.glob('*_' + f['file'].replace('.png', '(123).png'))
                assert frame.read_bytes().startswith(bytes.fromhex('89504e47'))
            still, = saved.glob('*Synthetic(206).png')
            assert still.read_bytes().startswith(bytes.fromhex('89504e47'))
        assert services.bookmark_snapshot_token() is before and not services._direct_download_candidates
    finally:
        services.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('case,expected', [('mismatch', '選び直し'), ('saved', '保存先'),
                                          ('remote', '通信状態'), ('stop', '取得停止')])
async def test_recommend_failure_actions(case, expected):
    from pixivvault_nicegui.ui.recommend_view import RecommendView
    services = ApplicationServices(1)
    client = Client(ui.page('/_uc_recommend'))
    art = Artwork(WORK, 'sample', 'artist', author_id=AUTHOR)

    def prepare(wid):
        if case == 'mismatch':
            return Artwork('9876', 'other', 'artist')
        if case == 'stop':
            raise VaultError('pixiv-network-stopped')
        raise RuntimeError('private-value')

    images = SimpleNamespace(needs_metadata=lambda wid: True, prepare_artwork=prepare)
    selection = RecommendationSelection(art, images)
    media = SimpleNamespace(needs_detail=lambda wid: False, select=lambda *args: selection,
                            reserved={WORK} if case == 'saved' else set(), close=lambda: None)
    try:
        with client:
            view = RecommendView(services)
            view.active = True
            view._media = media
            await view.open_work(WORK, generation=view._render_generation, work_ids=(WORK,))
            assert expected in view.notice.text and 'private-value' not in view.notice.text
            assert view._recommend_viewer.selection is None and selection.closed
            actions = view._open_actions.default_slot.children
            assert actions[-1].props['href'].endswith('/' + WORK)
            assert (len(actions) == 2) == (case in ('saved', 'remote'))
            view.close()
    finally:
        client.delete()
        services.close()


def test_run_failure_never_exposes_code():
    from pixivvault_nicegui.unified_download_state import end_message
    assert '取得停止' in end_message('failed', 'network_stopped')
    assert 'RuntimeError' not in end_message('failed', 'RuntimeError')


def test_card_grid_real_key_handler():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required to execute the Vue methods')
    grid = Path(__file__).parents[1] / 'src/pixivvault_nicegui/ui/card_grid.js'
    script = '''
    const assert = require('node:assert/strict');
    const fs = require('node:fs');
    global.MutationObserver = class {};
    const source = fs.readFileSync(process.argv[1], 'utf8');
    (async () => {
      const {default: component} = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
      const sent = [];
      const ctx = {...component.methods, grid_active:true, render_epoch:3, $emit: (name, payload) => sent.push(payload)};
      const card = {work_id:'101', open_without_image:true};
      for (const key of [' ', 'Enter']) {
        let prevented = false;
        const event = {key, preventDefault(){prevented=true}, stopPropagation(){}};
        ctx.onKey(event,card);
        assert(prevented);
        ctx.onKey({...event,repeat:true},card);
        ctx.onKey({...event,isComposing:true},card);
        ctx.onKey(event,{...card,disabled:true});
      }
      assert.deepEqual(sent.map(v => [v.work_id,v.action,v.epoch]),[['101','open',3],['101','open',3]]);
    })().catch(error => {console.error(error.message);process.exitCode=1});
    '''
    subprocess.run([node, '-e', script, str(grid)], check=True, timeout=15)


def native_media(tmp_path):
    from urllib.request import Request
    from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
    from pixivvault_nicegui.managed_network_stop_storage_binding import bind_new_native_storage
    from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
    from pixivvault_nicegui.ugoira_practical import PinnedUgoiraSource
    from test_stage5_r1_native_storage_binding import _profile, _cookie
    from stage5_generated_shared_owner import generated_shared_scope
    from test_legacy_failed_retry_parity import GeneratedTransport
    parent = tmp_path / 'storage'
    parent.mkdir()
    cookie = _cookie(tmp_path)
    cookie.write_bytes(cookie.read_bytes().replace(b'55_generatedonly', b'99_generatedonly'))
    scope, roots = _profile(tmp_path, 'synthetic', cookie, parent, prepare=True)
    shared = scope.shared_owner = generated_shared_scope(tmp_path)
    bind_new_native_storage(scope, parent)
    replies = GeneratedTransport()

    def respond(request, *_):
        assert request.get_method() == 'GET'
        return replies(Request(request.full_url))

    reader = create_shared_profile_reader(scope, cookie, shared.gate, transport=respond,
                                          shared_owner_check=shared._check_owner)
    services = ApplicationServices(
        live_client=reader, profile_root=scope.root, managed_network_stop_scope=scope,
        shared_network_stop_scope=shared, pixiv_download_root=roots['pixiv_download_root'],
        preferences_root=roots['preferences_root'], novel_fixture_root=roots['novel_download_root'],
        novel_fixture_source=PinnedNovelSource(reader, {}), ugoira_root=roots['ugoira_root'],
        ugoira_source=PinnedUgoiraSource(reader))
    services.configure_save_exports(roots['save_export_root'])
    services.preferences.set_setting('novel_save_format', 'txt')
    services.preferences.set_setting('ugoira_save_format', 'folder')
    return services


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['query', 'stop', 'append'])
async def test_ranking_choice_bound_to_failure_and_current_stop(change):
    from pixivvault_nicegui.ranking_source import RankingPage, RankingItem
    from test_w_dl_bookmarks_20261118 import remote

    services, reader, _ = setup()
    vault = services.ranking_source.vault = Premium('token-unavailable')
    client = Client(ui.page('/_uc_ranking_choice'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            if change == 'append':
                item = RankingItem(remote(987), 1, None, None, None, None)
                view.page = RankingPage(view.query(), 1, (item,), False, 'borrowed',
                                        route='borrowed', next_offset=30)
            await view.load(append=change == 'append')
            assert view._own_controls.visible and reader.calls == []
            button = view._own_controls.default_slot.children[-1]
            listener = next(x for x in button._event_listeners.values() if x.type == 'click')
            if change == 'query':
                view.tag.set_value('different')
            elif change == 'stop':
                vault.transport = SimpleNamespace(inspect_network_stop=lambda: {'state': 'stopped'})
            await listener.handler()
            if change == 'append':
                assert view.page.route == 'own-once' and view.page.page == 1
                assert [i.record.work_id for i in view.page.items] == ['123']
                assert reader.calls[-1][1]['page'] == 1
            else:
                assert not reader.calls and not view._own_controls.visible
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_failed_own_read_does_not_retry_automatically_or_reuse_previous_token():
    with opened() as (viewer, vault, own):
        await viewer._stage2_task
        def unreadable(wid):
            own.append(wid)
            raise ValueError('private-value')
        viewer._viewer_reader().get_artwork_pages = unreadable
        row, retry, button, link = viewer.viewer.page_recovery
        token = button.props['data-recovery']
        click(button)
        await viewer._stage2_task
        assert '自分のアカウント' in viewer.image_status.text
        assert 'private-value' not in viewer.image_status.text
        assert row.visible and retry.visible and not button.visible
        click(button, token)
        click(retry, token)
        assert viewer._stage2_task is None and own == [WORK]
