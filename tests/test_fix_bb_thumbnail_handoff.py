"""Delayed list image requests through the real view and ASGI media route."""

import asyncio
from base64 import b64decode
from dataclasses import replace
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from nicegui import Client, core, ui

from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.media import ImageBlob
from pixivvault_nicegui.media_routes import register_media_routes
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, LivePixivReadClient
from pixivvault_nicegui.recommendation_acquisition import PixivRecommendationAdapter
from pixivvault_nicegui.recommendation_media import RecommendationMediaSnapshot, _record
from pixivvault_nicegui.recommendation_state import RecommendationGroup, RecommendationSnapshot
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from pixivvault_nicegui.request_policy import current_lane, lane_scope
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView, _Services as AuthorServices
from pixivvault_nicegui.ui.author_saved_gallery import SavedAuthorGallery
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.recommend_view import RecommendView
from test_p3_viewer_author import Reader as AuthorReader
from test_recommendation_visual import _rendered, _work
from test_x_ctx_ranking_20261118 import click
from test_x_ctx_recommend_20261118 import make, open_view


# Fixed PNG response from the offline reader fixture. No artwork is generated.
PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR1sAAAAASUVORK5CYII=')


def media_client(services):
    app = FastAPI()
    register_media_routes(app, services.images)
    return TestClient(app)


def offline_reader():
    return SimpleNamespace(get_image_bytes=lambda url: PNG, close=lambda: None)


async def test_delayed_thumbnail_after_update_and_repeated_more_clicks(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    # Hold card requests as a delayed image loader would. Prefetch is a
    # separate ingress that could warm these sources before those requests.
    monkeypatch.setattr(RecommendView, '_prefetch_shelves', lambda self, kinds: None)
    services = make(tmp_path)
    reads = []

    def image(url):
        reads.append(url)
        return PNG

    services._vault_images = SimpleNamespace(get_image_bytes=image, close=lambda: None)
    works = tuple(_work(n) for n in range(1, 39))
    revision = 0

    def search(tag, page, mode):
        assert (tag, page) == ('tag', 1)
        return {'works': [dict(id=w.work_id, user_id=w.author_id, title=f'{w.title} #{revision}',
                               thumbnail_url=w.thumbnail_url, page_count=1, illust_type=0)
                          for w in works], 'total': len(works)}

    reco = services.recommendations
    reco.source.load = lambda: RecommendationSnapshot(
        sections=(('certain', (RecommendationGroup('tag', 'tag', works),)),), unavailable=())
    reco.acquisition.source = SimpleNamespace(search=search)
    reco.acquisition.trend_provider = lambda: [{'tag': 'tag'}]
    client = Client(ui.page('/_bb_thumbnail_handoff'))
    try:
        with client, media_client(services) as http:
            view = await open_view(services)

            def card_url(wid):
                return next(card['src'] for card in _rendered(view)
                            if card['work_id'] == wid)

            def expand():
                return next(n for n in view.body.descendants()
                            if n.props.get('data-testid') == 'recommend-expand')

            first_url = card_url('1')
            first_version = view._media.remote_pin.token
            revision += 1
            await click(view.update_button)
            assert view._media.remote_pin.token != first_version
            await click(expand())
            expanded_url = card_url('13')
            await click(expand())
            revision += 1
            await click(view.update_button)
            assert len(_rendered(view)) == 36
            assert view._media.works['1'].title == '1 #2'

            for wid, delayed_url in [('1', first_url), ('13', expanded_url)]:
                reply = http.get(delayed_url)
                assert reply.status_code == 200
                assert reply.headers['content-type'] == 'image/png'
                assert reply.headers['etag'] == http.get(card_url(wid)).headers['etag']
            assert http.get(first_url.replace('/1/0/thumb', '/2/0/thumb')).status_code == 404
            assert http.get(first_url.replace('/thumb.png', '/view.png')).status_code == 404
            assert reads == [works[0].thumbnail_url, works[12].thumbnail_url]

            view.close()
            assert http.get(first_url).status_code == 404
    finally:
        client.delete()
        services.close()


def test_rollover_releases_versions_and_only_real_misses_are_remembered():
    services = ApplicationServices(0)
    reads = []
    work = _work(101)

    def fetch(url):
        reads.append(url)
        if url.endswith('/gone.png'):
            raise HTTPStatusRejected(404)
        return PNG

    services._vault_images = SimpleNamespace(get_image_bytes=fetch, close=lambda: None)
    pin = RecommendationMediaSnapshot(services, (work,))
    try:
        with media_client(services) as http:
            old_url = pin.thumbnail_url(work.work_id)
            old_view_url = pin.remote_pin.url(work.work_id)
            for version in range(20):
                replacement = RecommendationMediaSnapshot(
                    services, (replace(work, title=f'Published {version}'),), previous=pin)
                pin.close()
                pin = replacement
                assert pin.thumbnail_url(work.work_id) == old_url
            assert len(services.images._versions) == 2
            assert len(services.images._thumbnail_owners) == 1
            assert http.get(old_view_url).status_code == 404
            assert http.get(old_url).status_code == 200
            assert http.head(old_url).status_code == 200

            missing = replace(work, thumbnail_url='https://i.pximg.net/fixture/gone.png')
            replacement = RecommendationMediaSnapshot(services, (missing,), previous=pin)
            pin.close()
            pin = replacement
            assert http.get(old_url).status_code == 404
            assert http.get(old_url).status_code == 404
            missing_url = pin.thumbnail_url(work.work_id)
            assert http.get(missing_url).status_code == 404
            assert http.get(missing_url).status_code == 204
            assert pin.thumbnail_url(work.work_id) is None
            assert reads == [work.thumbnail_url, missing.thumbnail_url]
    finally:
        pin.close()
        services.close()


async def test_bookmark_thumbnail_survives_library_publication(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(0)
    reader = offline_reader()
    record = _record(_work(101))
    services._cached_remote_bookmarks = (record.as_artwork(),)
    services.images.publish(None, RemoteBookmarkImages(reader, (record,)))
    client = Client(ui.page('/_bb_bookmark_handoff'))
    try:
        with client, media_client(services) as http:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            url = view.bookmarks.cards['101']['src']
            original = view._image_provider
            other = services.images.acquire()
            try:
                services.images.publish(None, RemoteBookmarkImages(reader, (record,)))
                view.reload()
                assert original.closed
                assert view._image_provider.token != original.token
            finally:
                other.close()
            assert http.get(url).status_code == 200
            assert view.bookmarks.cards['101']['src'] == url
            view.close()
            assert http.get(url).status_code == 404
    finally:
        client.delete()
        services.close()


async def test_author_refresh_hands_off_visible_thumbnails(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(0)
    reader = AuthorReader()
    reader.get_image_bytes = lambda url: PNG
    reader.close = lambda: None
    services.live_client = reader
    client = Client(ui.page('/_bb_author_handoff'))
    try:
        with client, media_client(services) as http:
            view = AuthorBrowseView(services, reader)
            monkeypatch.setattr(view.gallery, 'prefetch_thumbnails', lambda *args: None)
            await view.show('91', 'Author')
            url = view.gallery.cards['101'].data['src']
            previous = view.pin
            await view.show('91', 'Author', refresh=True)
            assert previous.closed
            assert http.get(url).status_code == 200
            assert view.gallery.cards['101'].data['src'] == url
            view.close()
    finally:
        client.delete()
        services.close()


async def test_saved_author_thumbnail_survives_library_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(0)
    work = LibraryWork(_record(_work(101)).as_artwork(), '201')
    library = LibrarySnapshot((work,))

    class Catalog(ReadonlyLocalMediaCatalog):
        def get(self, work_id, page_no, variant):
            self.url(work_id, page_no, variant)
            return ImageBlob(PNG, 'image/png', '"saved"')

    services.images.publish(Catalog(tmp_path, library), None)
    client = Client(ui.page('/_bb_saved_author_handoff'))
    try:
        with client, media_client(services) as http:
            gallery = SavedAuthorGallery(AuthorServices(services), card_size='large', status=lambda text: None)
            original = services.images.acquire()
            gallery.show_author(work.author_id, original, (work,))
            url = gallery.cards['101'].data['src']
            services.images.publish(Catalog(tmp_path, library), None)
            gallery.show_author(work.author_id, services.images.acquire(), (work,))
            assert original.closed
            assert http.get(url).status_code == 200
            assert gallery.cards['101'].data['src'] == url
            gallery.close()
    finally:
        client.delete()
        services.close()


async def test_learning_review_hands_off_an_existing_preview(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(0)
    services._vault_images = offline_reader()
    services.discovery = DiscoveryLearningService(tmp_path / 'learning', offline_reader())
    client = Client(ui.page('/_bb_learning_handoff'))
    try:
        with client, media_client(services) as http:
            view = LearningView(services)
            view.active = True
            view._review_open = True
            view.review_period.set_value('all')

            def row(wid):
                return dict(work_id=wid, title=f'Title {wid}', author_id='91', verdict='like',
                            thumbnail_url=f'https://i.pximg.net/fixture/{wid}.png')

            def card_url(wid):
                return next(node.props['src'] for node in view.review_bodies[True].descendants()
                            if str(node.props.get('src', '')).startswith(f'/media/{wid}/0/thumb.png'))

            view._review_rows = (row('101'),)
            await view._review_fetch_detail('101')
            url = card_url('101')
            previous = view._review_image_pin
            view._review_rows += (row('102'),)
            await view._review_fetch_detail('102')
            assert previous.closed
            assert http.get(url).status_code == 200
            assert card_url('101') == url
            view.close()
    finally:
        client.delete()
        services.close()


def test_recommendation_search_uses_interactive_lane_without_changing_learning_lane():
    calls = []

    def fetch(kind, url, *, deadline):
        calls.append((kind, current_lane()))
        return {'illustManga': {'data': [], 'total': 0}}

    class Reader:
        search_recommendation_illusts = LivePixivReadClient.search_recommendation_illusts
        require_identity = staticmethod(lambda: calls.append(('identity', current_lane())))
        _json = staticmethod(fetch)

    from pixivvault_nicegui.request_policy import read_operation_owner
    reader = Reader()
    with read_operation_owner(lambda: True):
        assert PixivRecommendationAdapter(reader).search('tag', 1, 'all')['total'] == 0
        with lane_scope('background'):
            assert reader.search_recommendation_illusts('tag')['total'] == 0
    assert calls == [('identity', 'interactive'), ('recommendation_search', 'interactive'),
                     ('identity', 'background'), ('recommendation_search', 'background')]
