"""Normal profile bootstrap, with HTTP bytes intercepted at the socket boundary."""

import asyncio
from base64 import b64decode
from html import escape
from io import BufferedReader, BytesIO
import json
import sqlite3
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.page import page
import pytest
from starlette.requests import Request

from pixivvault_nicegui import bootstrap, managed_network_stop_shared_scope, native_layout, native_startup, owned_https
from pixivvault_nicegui.native_startup import native_entry_arguments
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.recommendation_state import (
    RecommendationController, RecommendationGroup, RecommendationSnapshot, RecommendationWork,
)
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from pixivvault_nicegui.ui.gallery import GalleryView
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.unfollowed_authors_view import UnfollowedAuthorsView
from pixivvault_nicegui.pixiv_write_client import _csrf_from_home
from pixivvault_nicegui.preferences import PreferencesStore
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons
from stage5_generated_shared_owner import generated_shared_scope
from test_stage5_r1_native_storage_binding import _cookie, _profile
from test_ad_i09_action_boundary_20261119 import payload as learning_payload
from test_ranking_source import row as ranking_row
from test_x_ctx_ranking_20261118 import card_click, click as click_menu
from test_x_ctx_recommend_20261118 import item as recommend_item, open_view as open_recommendation
from z_learning_support_20261118 import candidate, seed_candidates, settled
from pixivvault_nicegui.managed_network_stop_storage_binding import bind_new_native_storage


TOKEN = 'a' * 40
ACCOUNT = '55'
AUTHOR = '81'
WORK = '901'
RECEIPT = '1701'
THUMBNAIL = 'https://i.pximg.net/fixture.png'
ORIGINAL = f'https://i.pximg.net/img-original/img/2026/01/01/00/00/00/{WORK}_p0.png'
PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+bB9kAAAAASUVORK5CYII=')
ENTRANCES = {'viewer', 'ranking-menu', 'author', 'recommend-menu', 'recommend-inline',
             'learning', 'unfollowed'}


def home(*, token_in_next=False, fallback=True):
    state = {'api': {'token': TOKEN}} if token_in_next else {}
    next_data = {'props': {'pageProps': {
        'isLoggedIn': True, 'gaUserData': {'id': ACCOUNT},
        'serverSerializedPreloadedState': json.dumps(state),
    }}}
    extra = f'<meta name="csrf-token" content="{TOKEN}">' if fallback else ''
    return (f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script>'
            f'{extra}').encode()


@pytest.mark.parametrize('markup', [
    home(),
    home(token_in_next=True),
    b'<script id="__NEXT_DATA__" type="application/json">bad</script>'
    + f'<script>{{"token":"{TOKEN}"}}</script>'.encode(),
    (f"<meta id=\"meta-global-data\" content='{escape(json.dumps({'token': TOKEN}))}'>").encode(),
    f'<script>{{"token":"{TOKEN}"}}</script><meta name="csrf-token" content="{"b" * 40}">'.encode(),
])
def test_original_csrf_fallbacks(markup):
    assert _csrf_from_home(markup) == TOKEN


def pre_version_off(path):
    store = PreferencesStore(path)
    store.set_setting('pixiv_actions_enabled', '0')
    store.set_setting('extension_bridge_enabled', '0')
    store.close()
    db = sqlite3.connect(path)
    try:
        db.execute('PRAGMA user_version=0')
    finally:
        db.close()


def test_old_off_migrates_once_and_new_off_survives(tmp_path):
    path = tmp_path / 'preferences.sqlite3'
    pre_version_off(path)
    store = PreferencesStore(path)
    try:
        assert store.get_setting('pixiv_actions_enabled') == '1'
        assert store.get_setting('extension_bridge_enabled') == '0'
        store.set_setting('pixiv_actions_enabled', '0')
        revision = store.snapshot().revision
    finally:
        store.close()
    store = PreferencesStore(path)
    try:
        assert store.get_setting('pixiv_actions_enabled') == '0'
        assert store.snapshot().revision == revision
    finally:
        store.close()


@pytest.mark.parametrize('save_new_choice', [False, True])
def test_failed_migration_opens_and_never_overrides_new_choice(tmp_path, caplog, save_new_choice):
    path = tmp_path / 'preferences.sqlite3'
    pre_version_off(path)
    db = sqlite3.connect(path)
    try:
        db.execute("""CREATE TRIGGER reject_migration BEFORE DELETE ON preferences_values
                      BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
    finally:
        db.close()
    store = PreferencesStore(path)
    try:
        assert store.get_setting('pixiv_actions_enabled') == '0'
        assert 'pixiv_actions_preference_migration_deferred' in caplog.text
        if save_new_choice:
            store.set_setting('pixiv_actions_enabled', '0')
    finally:
        store.close()
    db = sqlite3.connect(path)
    try:
        db.execute('DROP TRIGGER reject_migration')
    finally:
        db.close()
    store = PreferencesStore(path)
    try:
        assert store.get_setting('pixiv_actions_enabled') == ('0' if save_new_choice else '1')
    finally:
        store.close()


class Wire:
    def __init__(self, failure=None):
        self.failure = failure
        self.bookmarks = {}
        self.followed = False
        self.requests = []
        self.raw_requests = []

    @property
    def posts(self):
        return [request for request in self.requests if request[0] == 'POST']

    def response(self, method, url, headers, data):
        self.requests.append((method, url, headers, data))
        path = urlsplit(url).path
        if method == 'POST':
            if self.failure in (403, 429):
                return self.failure, 'application/json', b'{"error":true}'
            if path == '/bookmark_add.php':
                self.followed = True
                body = {}
            elif path.endswith('/add'):
                kind = path.split('/')[2][:-1]
                self.bookmarks[kind] = {'id': RECEIPT, 'private': False}
                body = {} if self.failure == 'no-receipt' else {'last_bookmark_id': RECEIPT}
            else:
                kind = path.split('/')[2][:-1]
                self.bookmarks.pop(kind)
                body = {}
        elif path == '/':
            if self.failure == 'expired':
                return 200, 'text/html', b'<html>Logged out</html>'
            return 200, 'text/html', home(fallback=self.failure != 'format')
        elif path == '/ajax/user/extra':
            body = {'id': ACCOUNT}
        elif path == '/ranking.php':
            row = ranking_row(int(WORK))
            row['user_id'] = int(AUTHOR)
            return 200, 'application/json', json.dumps({'contents': [row]}).encode()
        elif path == f'/ajax/user/{AUTHOR}/profile/all':
            body = {'illusts': {}, 'manga': {}}
        elif path in (f'/ajax/user/{ACCOUNT}/illusts/bookmarks', f'/ajax/user/{ACCOUNT}/novels/bookmarks'):
            query = parse_qs(urlsplit(url).query)
            include = ('/illusts/' in path and query.get('rest') == ['show']
                       and query.get('offset') == ['0'])
            body = {'works': [{'id': WORK, 'userId': AUTHOR, 'userName': 'Synthetic',
                               'title': 'Synthetic', 'url': THUMBNAIL, 'tags': []}] if include else []}
        elif path == f'/ajax/illust/{WORK}/pages':
            body = [{'urls': {'original': ORIGINAL, 'small': THUMBNAIL, 'regular': ORIGINAL},
                     'width': 1, 'height': 1}]
        elif path in ('/fixture.png', urlsplit(ORIGINAL).path):
            return 200, 'image/png', PNG
        elif path.endswith('/following'):
            query = parse_qs(urlsplit(url).query)
            public = query.get('rest') == ['show'] and query.get('offset') == ['0']
            body = {'users': [{'userId': AUTHOR, 'userName': 'Synthetic'}]
                    if self.followed and public else []}
        elif path in (f'/ajax/illust/{WORK}', f'/ajax/novel/{WORK}'):
            kind = path.split('/')[2]
            body = {'id': WORK, 'userId': AUTHOR, 'bookmarkData': self.bookmarks.get(kind),
                    'title': 'Synthetic novel', 'content': 'Synthetic body', 'userName': 'Synthetic',
                    'aiType': 1}
        else:
            pytest.fail(f'unexpected synthetic HTTP route: {method} {path}')
        return 200, 'application/json', json.dumps({'error': False, 'body': body}).encode()

    def connect(self, connection):
        connection.auto_open = 0
        connection.sock = WireSocket(self)


class WireSocket:
    """Socket substitute for http.client. Never opens a socket or resolves DNS."""

    def __init__(self, wire):
        self.wire = wire
        self.sent = bytearray()

    def settimeout(self, _):
        pass

    def sendall(self, chunk):
        self.sent.extend(chunk)

    def makefile(self, *_args, **_kwargs):
        self.wire.raw_requests.append(bytes(self.sent))
        header, data = self.sent.split(b'\r\n\r\n', 1)
        request_line, *lines = header.decode('latin-1').split('\r\n')
        method, url, _ = request_line.split()
        headers = {k.lower(): v.strip() for k, v in (line.split(':', 1) for line in lines)}
        status, content_type, body = self.wire.response(method, url, headers, bytes(data))
        return BufferedReader(BytesIO(
            f'HTTP/1.1 {status} Synthetic\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n'
            'Connection: close\r\n\r\n'.encode() + body))

    def close(self):
        pass


def test_csrf_home_request_wire_headers(tmp_path, monkeypatch):
    from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient
    from pixivvault_nicegui.pixiv_write_client import PixivWriteClient

    wire = Wire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    reader = LivePixivReadClient(_cookie(tmp_path))
    writer = PixivWriteClient(reader)
    try:
        assert writer._csrf_token(ACCOUNT) == TOKEN
        raw = wire.raw_requests[0]
        assert raw.startswith(b'GET / HTTP/1.1\r\n')
        for line in (
            b'User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36',
            b'Accept: */*',
            b'Referer: https://www.pixiv.net/',
            b'Accept-Language: ja,en-US;q=0.9,en;q=0.8',
            b'Accept-Encoding: identity',
            b'Connection: keep-alive',
        ):
            assert line.lower() + b'\r\n' in raw.lower()
    finally:
        writer.close()
        reader.close()

def click(binding, action):
    return binding.click(action, binding._selections[action].token)


async def exercise_entry(entrance, services, wire, monkeypatch):
    if entrance == 'viewer':
        view = GalleryView(services)
        try:
            view.replace_artworks((Artwork(WORK, 'Synthetic', 'Synthetic', author_id=AUTHOR),))
            view.open(WORK)
            binding = view._pixiv_actions
            assert not wire.requests
            assert await click(binding, 'bookmark'), binding.notice.text
            assert await click(binding, 'bookmark'), binding.notice.text
            assert await click(binding, 'follow'), binding.notice.text
        finally:
            view.close()
        return ['/ajax/illusts/bookmarks/add', '/ajax/illusts/bookmarks/delete', '/bookmark_add.php']

    if entrance == 'ranking-menu':
        view = RankingView(services)
        try:
            view.set_active(True)
            await view.load()
            assert WORK in view.gallery.cards, view.notice.text
            assert not wire.posts
            await card_click(view, WORK, 'bookmark')
        finally:
            view.close()
        return ['/ajax/illusts/bookmarks/add']

    if entrance == 'author':
        view = AuthorBrowseView(services, services.live_client)
        try:
            await view.show(AUTHOR, 'Synthetic')
            assert not wire.posts
            assert await click(view.follow_actions, 'follow'), view.follow_actions.notice.text
        finally:
            view.close()
        return ['/bookmark_add.php']

    if entrance.startswith('recommend-'):
        work = RecommendationWork(WORK, 'Synthetic', AUTHOR, 'Synthetic')
        snapshot = RecommendationSnapshot(
            sections=(('superlike', (RecommendationGroup('s', 'SuperLike', (work,)),)),),
            unavailable=())
        controller = RecommendationController(SimpleNamespace(load=lambda: snapshot), None)
        monkeypatch.setattr(services, 'recommendations', controller)
        view = await open_recommendation(services, on_open=lambda _work: None)
        try:
            assert not wire.requests
            if entrance == 'recommend-menu':
                menu_id = f'recommend-pixiv-context-superlike-{WORK}'
                opener = next(node for node in view.body.descendants()
                              if node.props.get('data-testid') == f'{menu_id}-open')
                menu = next(node for node in view.body.descendants()
                            if node.props.get('data-testid') == menu_id)
                for label in ('ブックマークする', 'pixivでフォローする'):
                    await click_menu(opener)
                    item = recommend_item(view, 'superlike', WORK, label)
                    assert item.parent_slot.parent is menu
                    await click_menu(item, args=item.props['data-action-token'])
                return ['/ajax/illusts/bookmarks/add', '/bookmark_add.php']
            buttons = {node.props.get('data-testid'): node for node in view.body.descendants()}
            prefix = f'recommend-action-superlike-{WORK}-'
            for kind in ('bookmark', 'follow'):
                button = buttons[prefix + kind]
                await click_menu(button, args=button.props['data-action-token'])
            return ['/ajax/illusts/bookmarks/add', '/bookmark_add.php']
        finally:
            view.close()

    if entrance == 'learning':
        # Retained Discovery images require the committed reader identity.
        assert await asyncio.to_thread(services.live_client.require_identity) == ACCOUNT
        data = candidate(0, author=int(AUTHOR))
        data.update(work_id=WORK, thumbnail_url=THUMBNAIL)
        seed_candidates(services.discovery, [data])
        view = LearningView(services)
        try:
            view._initial_done = True
            await settled(view)
            view.set_active(True)
            await settled(view)
            view._on_loaded(SimpleNamespace(args=view._image_url))
            assert view.bookmark_button.enabled
            assert not wire.posts
            for count in (1, 2):
                await view._on_learning_bookmark(SimpleNamespace(args=learning_payload(view)))
                assert len(wire.posts) == count, (view.status.text, [request[:2] for request in wire.requests])
        finally:
            view.close()
        return ['/ajax/illusts/bookmarks/add', '/ajax/illusts/bookmarks/delete']

    assert entrance == 'unfollowed'
    view = UnfollowedAuthorsView(services)
    try:
        view.show()
        view.kind.set_value('illustration')
        view.visibility.set_value('show')
        assert await view.refresh(), view.notice.text
        assert not wire.posts
        binding, = view.follow_actions
        assert await click(binding, 'follow'), binding.notice.text
    finally:
        view.close()
    return ['/bookmark_add.php']


@pytest.mark.parametrize('failure, message, posts', [
    (None, None, 5),
    ('no-receipt', None, 5),
    ('expired', 'Cookie', 0),
    ('format', 'ページ形式', 0),
    (403, '拒否', 1),
    (429, '停止', 1),
    ('stopped', '停止', 0),
    *((entrance, None, None) for entrance in sorted(ENTRANCES)),
])
def test_native_profile_cold_actions(tmp_path, monkeypatch, failure, message, posts):
    profile = tmp_path / 'profile'
    save = tmp_path / 'save'
    save.mkdir()
    args = native_entry_arguments(['--native', '--profile-root', str(profile)])
    monkeypatch.setattr(managed_network_stop_shared_scope, 'open_existing_windows_user_stop',
                        lambda: generated_shared_scope(tmp_path))
    real_find_spec = bootstrap.importlib.util.find_spec
    monkeypatch.setattr(bootstrap.importlib.util, 'find_spec',
                        lambda name, *a, **kw: object() if name == 'webview'
                        else real_find_spec(name, *a, **kw))
    monkeypatch.setattr(native_layout, 'current_startup_layout',
                        lambda: SimpleNamespace(width=960, height=720, x=0, y=0))
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app.native, 'window_args', {})
    monkeypatch.setattr(app.native, 'settings', {})
    wire = Wire(failure)
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))

    scope, roots = _profile(tmp_path, profile.name, _cookie(tmp_path), save, prepare=True)
    bind_new_native_storage(scope, save)
    pre_version_off(roots['preferences_root'] / 'preferences.sqlite3')
    if failure == 'stopped':
        generated_shared_scope(tmp_path).gate.trip(429)
    monkeypatch.setattr(native_startup, 'register_profile_recovery',
                        lambda _binding, **reasons: pytest.fail(f'unexpected recovery: {reasons}'))

    async def act(services):
        assert services.live_client is not None
        assert services.pixiv_actions is not None
        assert services.pixiv_actions.cached_verified_account_id is None
        assert wire.requests == []
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        client = Client(page('/cold-pixiv-actions', reconnect_timeout=1),
                        request=Request({'type': 'http', 'path': '/cold-pixiv-actions',
                                         'headers': [], 'query_string': b''}))
        with client:
            if failure in ENTRANCES:
                try:
                    routes = await exercise_entry(failure, services, wire, monkeypatch)
                    assert [entry[1] for entry in wire.posts] == routes
                finally:
                    client.delete()
                return
            binding = PixivActionButtons(services)
            try:
                if message is not None:
                    binding.bind(WORK, AUTHOR)
                    assert binding.bookmark.enabled
                    assert not await click(binding, 'bookmark')
                    assert message in binding.notice.text
                    assert len(wire.posts) == posts
                    if failure in (403, 429, 'stopped'):
                        assert generated_shared_scope(tmp_path).gate.snapshot().blocked
                        assert not await click(binding, 'bookmark')
                        assert len(wire.posts) == posts
                    return
                binding.bind(WORK, AUTHOR)
                assert await click(binding, 'bookmark'), binding.notice.text
                assert await click(binding, 'bookmark'), binding.notice.text
                novel = NovelDownloadView(services, navigate=lambda _: None)
                try:
                    novel.change_work_id(WORK)
                    novel.author_input.set_value(AUTHOR)
                    assert await novel.lookup(), novel.notice.text
                    assert await click(novel.pixiv_actions, 'bookmark'), novel.pixiv_actions.notice.text
                    assert await click(novel.pixiv_actions, 'bookmark'), novel.pixiv_actions.notice.text
                    assert await click(novel.pixiv_actions, 'follow'), novel.pixiv_actions.notice.text
                finally:
                    novel.close()
            finally:
                binding.close()
                client.delete()
        routes = [
            '/ajax/illusts/bookmarks/add', '/ajax/illusts/bookmarks/delete',
            '/ajax/novels/bookmarks/add', '/ajax/novels/bookmarks/delete', '/bookmark_add.php',
        ]
        assert [entry[1] for entry in wire.posts] == routes
        for _, _, headers, _ in wire.posts:
            assert headers['x-csrf-token'] == TOKEN
            assert headers['origin'] == 'https://www.pixiv.net'
            assert 'PHPSESSID=' in headers['cookie']
        for post, kind, referer in zip(wire.posts[::2], ('illust', 'novel', 'user'),
                                      (f'/artworks/{WORK}', f'/novel/show.php?id={WORK}', f'/users/{AUTHOR}')):
            assert post[2]['referer'] == 'https://www.pixiv.net' + referer
            if kind != 'user':
                assert json.loads(post[3]) == {f'{kind}_id': WORK, 'restrict': 0, 'tags': [], 'comment': ''}
        for post in wire.posts[1:4:2]:
            assert parse_qs(post[3].decode()) == {'bookmark_id': [RECEIPT]}
        assert parse_qs(wire.posts[-1][3].decode()) == {
            'mode': ['add'], 'type': ['user'], 'user_id': [AUTHOR], 'restrict': ['0'], 'format': ['json'],
        }

    launched = []
    def use_without_window(**kwargs):
        assert kwargs['native'] is True and kwargs['show'] is False
        services = getattr(app.state, _APP_KEY)
        launched.append(services)
        asyncio.run(act(services))

    monkeypatch.setattr(ui, 'run', use_without_window)
    assert bootstrap.main(args) == 0
    assert len(launched) == 1 and launched[0].closed
