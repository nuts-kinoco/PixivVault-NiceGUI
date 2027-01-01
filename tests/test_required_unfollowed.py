import asyncio
from required_network_guard import no_network
from io import BytesIO
from threading import Event, Lock
from types import SimpleNamespace
import pytest
from PIL import Image
from nicegui import Client, ui
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView


def row(uid, wid='21', name='Generated', thumb=True):
    return dict(user_id=uid, id=wid, user_name=name,
                thumb_url='https://i.pximg.net/generated.jpg' if thumb else '')


class Reader:
    def __init__(self):
        self.calls=[];self.identity='7';self.routes={}
    def verify_identity(self):self.calls.append('verify');return self.identity
    def require_identity(self):return self.identity
    def get_following_users(self, uid, rest_type):
        self.calls.append(('follow',rest_type))
        return [dict(user_id='10')] if rest_type=='show' else [dict(user_id='11')]
    def get_bookmarked_works(self,uid,rest_type):
        self.calls.append(('illustration',rest_type));return self.routes.get(('illustration',rest_type),[])
    def get_bookmarked_novels(self,uid,rest_type):
        self.calls.append(('novel',rest_type));return self.routes.get(('novel',rest_type),[])
    def get_image_bytes(self,url):
        out=BytesIO();Image.new('RGB',(12,12),'blue').save(out,format='PNG');return out.getvalue()
    def close(self):pass


def fetch(reader,**kw):
    from pixivvault_nicegui.unfollowed_authors import fetch_unfollowed_authors
    return fetch_unfollowed_authors(reader,**kw)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['illustration', 'novel'])
async def test_author_row_uses_bookmark_title_and_profile_without_detail_lookup(kind):
    from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient
    from pixivvault_nicegui.ui.unfollowed_authors_view import UnfollowedAuthorsView

    reader = LivePixivReadClient.__new__(LivePixivReadClient)
    fixture = Reader()
    reader._ensure_open = lambda: None
    reader.verify_identity = reader.require_identity = lambda: '7'
    reader.get_following_users = fixture.get_following_users
    work = dict(id='21', userId='91', userName='作者', title='代表の題名',
                url='https://i.pximg.net/work.png', profileImageUrl='https://i.pximg.net/profile.png')
    pages = iter([[work], []])
    requests, images = [], []
    def response(route, url, *, deadline):
        requests.append(route)
        return {'works': next(pages)}
    def image(url):
        images.append(url)
        return fixture.get_image_bytes(url)
    reader._json = response
    reader.get_display_image_bytes = image
    client = Client(ui.page('/_unfollowed_profile_' + kind))
    try:
        with client:
            view = UnfollowedAuthorsView(SimpleNamespace(live_client=reader))
            view.show()
            view.kind.set_value(kind)
            view.visibility.set_value('show')
            assert await view.refresh()
            nodes = list(view.rows.descendants())
            assert '代表作: 代表の題名' in [getattr(n, 'text', '') for n in nodes]
            assert requests == ['bookmarks', 'bookmarks']
            assert sorted(images) == sorted([work['url'], work['profileImageUrl']])
            for testid in ('unfollowed-thumb', 'unfollowed-profile'):
                node, = [n for n in nodes if n.props.get('data-testid') == testid]
                assert node.source.startswith('data:image/jpeg;base64,')
            view.close()
    finally:
        client.delete()


def test_invalid_profile_does_not_drop_representative_work():
    reader = Reader()
    reader.routes['illustration', 'show'] = [
        dict(row('91'), title='作品', profile_img_url='file:///invalid')]
    author, = fetch(reader).authors
    assert author.work_title == '作品' and not author.profile_img_url


@pytest.mark.asyncio
async def test_next_authors_only_load_new_images_and_profile_failure_is_local():
    from pixivvault_nicegui.ui.unfollowed_authors_view import UnfollowedAuthorsView

    reader = Reader()
    rows = [row(str(100 + i), str(200 + i), thumb=False) for i in range(51)]
    rows[0].update(row('100'), profile_img_url='https://i.pximg.net/unavailable.png')
    rows[50]['profile_img_url'] = 'https://i.pximg.net/last.png'
    reader.routes['illustration', 'show'] = rows
    images = []
    def image(url):
        images.append(url)
        if url.endswith('unavailable.png'):
            raise OSError()
        return reader.get_image_bytes(url)
    reader.get_display_image_bytes = image
    client = Client(ui.page('/_unfollowed_more_images'))
    try:
        with client:
            view = UnfollowedAuthorsView(SimpleNamespace(live_client=reader))
            view.show()
            assert await view.refresh()
            assert len(images) == 2
            await view.show_more()
            assert len(view.follow_actions) == 51 and not view.more.visible
            assert len(images) == 3 and images[-1] == rows[50]['profile_img_url']
            thumb = next(n for n in view.rows.descendants()
                         if n.props.get('data-testid') == 'unfollowed-thumb')
            assert thumb.source.startswith('data:image/jpeg;base64,')
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', [401, 403, 429, 'managed', 'process'])
async def test_unfollowed_stop_cancels_remaining_images_and_later_pages(reason):
    from pixivvault_nicegui.acquisition_stop import RemoteRateStopped
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
    from pixivvault_nicegui.ui.unfollowed_authors_view import UnfollowedAuthorsView

    reader = Reader()
    rows = [row(str(100 + i), str(200 + i), thumb=False) for i in range(101)]
    start = 50 if reason == 'managed' else 0
    for item in rows[start:]:
        item['profile_img_url' if reason == 401 else 'thumb_url'] = 'https://i.pximg.net/test.png'
    reader.routes['illustration', 'show'] = rows
    images = []

    def refused(url):
        images.append(url)
        if reason == 'managed':
            raise ManagedNetworkStopped(429)
        if reason == 'process':
            raise RemoteRateStopped()
        raise HTTPStatusRejected(reason)

    reader.get_display_image_bytes = refused
    client = Client(ui.page('/_unfollowed_stop_' + str(reason)))
    try:
        with client:
            view = UnfollowedAuthorsView(SimpleNamespace(live_client=reader))
            view.show()
            await view.refresh()
            if start:
                assert not images
                await view.show_more()
            assert 1 <= len(images) <= 8  # only the already dispatched group
            guidance = '再起動' if reason == 'process' else '取得停止の確認・回復'
            assert guidance in view.notice.text
            assert '読込中' not in [getattr(n, 'text', '') for n in view.rows.descendants()]
            count = len(images)
            await view.show_more()
            assert len(images) == count and guidance in view.notice.text
            view.close()
    finally:
        client.delete()


def test_routes_dedupe_following_and_missing_preview():
    reader=Reader()
    reader.routes={('illustration','show'):[row('10'),row('11'),row('0'),row('12',name='-----'),row('13',thumb=False)],
                   ('novel','hide'):[row('013','22'),row('14','23')]}
    result=fetch(reader,kinds=('illustration','novel'),visibilities=('show','hide'))
    assert [a.author_id for a in result.authors]==['13','14']
    assert result.authors[0].thumbnail.endswith('generated.jpg')
    assert result.authors[0].kind=='novel'
    assert reader.calls==['verify',('illustration','show'),('illustration','hide'),
                          ('novel','show'),('novel','hide'),('follow','show'),('follow','hide')]
    empty = Reader()
    assert not fetch(empty,kinds=('novel',),visibilities=('show',)).authors
    assert empty.calls == ['verify', ('novel', 'show')]


def test_selected_route_only_and_no_partial_success():
    reader=Reader();reader.routes[('novel','hide')]=[row('20')]
    assert len(fetch(reader,kinds=('novel',),visibilities=('hide',)).authors)==1
    assert ('illustration','show') not in reader.calls and ('novel','show') not in reader.calls
    def broken():
        yield row('21')
        raise OSError('private path cookie')
    reader.routes[('novel','hide')]=broken()
    with pytest.raises(ValueError,match='unfollowed-author-fetch-failed'):
        fetch(reader,kinds=('novel',),visibilities=('hide',))


@pytest.mark.parametrize('case',['identity','cancel','unsafe_url','limit'])
def test_incomplete_or_untrusted_result_is_rejected(case):
    reader=Reader();reader.routes[('illustration','show')]=[row('20'),row('21')]
    kw=dict(kinds=('illustration',),visibilities=('show',))
    if case=='identity':reader.require_identity=lambda:'8'
    if case=='cancel':kw['is_current']=lambda:False
    if case=='unsafe_url':reader.routes[('illustration','show')][0]['thumb_url']='file:///secret'
    if case=='limit':kw['max_items_per_route']=1
    with pytest.raises(ValueError):fetch(reader,**kw)


@pytest.mark.asyncio
async def test_real_ui_entry_explicit_fetch_zero_error_and_closed_result():
    s=ApplicationServices(1);reader=Reader();s.live_client=reader
    client=Client(ui.page('/_required_unfollowed'))
    try:
        with client:
            owner=ManagedDownloadView(s)
            assert hasattr(owner,'unfollowed_button')
            owner.open_unfollowed()
            view=owner.unfollowed_view
            assert not reader.calls
            assert await view.refresh()
            assert '0' in view.notice.text and not view.busy
            gate,entered=Event(),Event()
            def slow(*a,**kw):entered.set();gate.wait(3);return [row('20')]
            reader.get_bookmarked_works=slow
            task=asyncio.create_task(view.refresh())
            await asyncio.to_thread(entered.wait,2)
            view.hide();gate.set()
            assert not await task
            assert view.authors==()
            owner.open_unfollowed()
            reader.get_bookmarked_works=lambda *a,**kw:(_ for _ in ()).throw(OSError('private credential'))
            assert not await view.refresh()
            assert '取得できません' in view.notice.text and 'private' not in view.notice.text
            owner.close()
    finally:client.delete();s.close()


@pytest.mark.asyncio
async def test_thumbnails_are_local_bounded_and_dialog_owned():
    from pixivvault_nicegui.ui.unfollowed_authors_view import UnfollowedAuthorsView
    reader=Reader();reader.routes[('illustration','show')]=[row(str(100+i)) for i in range(12)]
    lock=Lock();active=peak=0;gate=Event()
    original=reader.get_image_bytes
    def image(url):
        nonlocal active,peak
        with lock:active+=1;peak=max(peak,active)
        gate.wait(2)
        try:return original(url)
        finally:
            with lock:active-=1
    reader.get_image_bytes=image
    s=SimpleNamespace(live_client=reader);client=Client(ui.page('/_required_unfollowed_thumbs'))
    try:
        with client:
            view=UnfollowedAuthorsView(s);view.show()
            task=asyncio.create_task(view.refresh())
            for _ in range(100):
                if peak==8:break
                await asyncio.sleep(.01)
            assert peak==8
            gate.set();assert await task
            images=[x for x in view.rows.descendants() if x.props.get('data-testid')=='unfollowed-thumb']
            assert len(images)==12 and all(x.source.startswith('data:image/jpeg;base64,') for x in images)
            view.hide();view.close()
    finally:gate.set();client.delete()
