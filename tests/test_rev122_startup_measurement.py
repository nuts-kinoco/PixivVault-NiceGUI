"""Trace assertions use neutral in-memory state and never launch an application."""
from datetime import datetime
from io import StringIO
from types import SimpleNamespace
import asyncio
import re
import socket

import pytest

from pixivvault_nicegui import crash_evidence
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.ui.library_view import LibraryView


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*_args, **_kwargs):
        raise AssertionError('test must not use the network')
    connect = socket.socket.connect
    def checked_connect(sock, address):
        # Windows' asyncio self-pipe needs numeric loopback on creation.
        if type(address) is tuple and address[0] in ('127.0.0.1', '::1'):
            return connect(sock, address)
        return deny()
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', checked_connect)


@pytest.fixture
def trace(monkeypatch):
    stream = StringIO()
    monkeypatch.setattr(crash_evidence, '_active', crash_evidence._Capture(stream))
    def rows():
        data = []
        for line in stream.getvalue().splitlines():
            assert line.startswith('PV_STARTUP_V1 ')
            fields = dict(word.split('=', 1) for word in line.split()[1:])
            assert set(fields) <= {'stage', 'utc', 'elapsed_ms', 'count', 'authors', 'visible'}
            assert datetime.fromisoformat(fields['utc']).utcoffset().total_seconds() == 0
            assert re.fullmatch(r'[0-9]+', fields['elapsed_ms'])
            data.append(fields)
        return data
    return rows


def test_log_capacity_privacy_and_unavailable_sink(trace, monkeypatch):
    record = crash_evidence.record_startup_phase
    record('synthetic-private-path')
    record('library_first_published', count='synthetic-cookie-path')
    record('library_first_published', count=True)
    record('library_first_published', count=-1)
    record('library_first_published', count=2**31)
    for _ in range(40):
        record('library_first_published', count=7)
        record('learning_fetch_begin')
        record('library_grid_final', count=3, authors=1, visible=1)
    record('library_grid_final', count=7, authors=2, visible=2)
    rows = trace()
    assert [r['stage'] for r in rows].count('library_first_published') == 1
    assert [r['stage'] for r in rows].count('learning_fetch_begin') == 3
    assert [r['count'] for r in rows if r['stage'] == 'library_grid_final'] == ['3','7']
    def fail(_text):
        raise OSError('synthetic-private-path')
    monkeypatch.setattr(crash_evidence._active, 'stream', SimpleNamespace(write=fail))
    record('library_first_begin')
    monkeypatch.setattr(crash_evidence, '_active', None)
    record('library_first_begin')


@pytest.mark.parametrize('state', ['complete', 'cancelled', 'reused'])
async def test_real_media_startup_stage_order(trace, state):
    startup = NativeMediaStartup(yield_seconds=0)
    service = SimpleNamespace(
        closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
        media_startup=startup, library=SimpleNamespace(works=()))
    def background_factory():
        def background(_should_stop):
            if state == 'cancelled':
                startup.cancel_background()
        return (background,)
    if state != 'reused':
        startup.background_steps.append(background_factory)
    async def first(*, priority_limit):
        service.library = SimpleNamespace(works=('anonymous-fixture-a',))
        return (), () if state == 'reused' else ('anonymous-fixture-b',)
    def verify(ids, **_options):
        return len(ids), (), False
    async def final():
        service.library = SimpleNamespace(works=('anonymous-fixture-a','anonymous-fixture-b'))
    service.refresh_library_snapshot_startup = first
    service.refresh_library_snapshot = final
    service.verify_managed_works_chunk = verify
    startup.start(service)
    await startup.drain(include_background=True)
    rows = trace()
    seen = [r['stage'] for r in rows]
    assert seen[:3] == ['media_start','library_first_begin','library_first_published']
    assert rows[2]['count'] == '1'
    if state == 'complete':
        assert seen[3:] == ['background_begin','background_verified','library_final_begin',
                            'library_final_published','background_ready','background_drained']
        assert rows[6]['count'] == '2'
        assert startup.ready and startup.background_done
    elif state == 'reused':
        assert seen[3:] == ['library_final_reused'] and rows[3]['count'] == '1'
        assert startup.ready and startup.background_done
    else:
        assert seen[3:] == ['background_begin','background_interrupted']
        assert not startup.ready and startup.background_cancelled
    assert list(int(r['elapsed_ms']) for r in rows) == sorted(int(r['elapsed_ms']) for r in rows)


@pytest.mark.parametrize('outcome', ['yielded', 'stale'])
async def test_real_learning_await_and_append_boundaries(trace, outcome):
    view = object.__new__(LearningView)
    ready, resume = asyncio.Event(), asyncio.Event()
    view.active = True
    view._initial_epoch = 1
    view._refill_epoch = 4
    view._refill = SimpleNamespace(arm=lambda _: None)
    view._refill_clock = lambda: 0
    view._initial_done = False
    view.services = SimpleNamespace()
    view.state = SimpleNamespace(closed=False, current_artwork=None)
    view._initial_current = lambda epoch, _: epoch == view._initial_epoch
    async def initialize_once(_, *, is_current):
        assert is_current()
        ready.set()
        await resume.wait()
        return SimpleNamespace(failed=False)
    async def refill_snapshot():
        return SimpleNamespace(artworks=('neutral-sensitive-code', 'neutral-other-code')), ()
    def apply(batch, _, epoch):
        assert len(batch.artworks) == 2 and epoch == 4
        return 1
    view.discovery = SimpleNamespace(initialize_once=initialize_once, refill_snapshot=refill_snapshot)
    view._append_refill = apply
    view.refresh = view._update_buttons = view._render_refill_status = lambda: None
    task = asyncio.create_task(view._load_initial_candidates(1, object()))
    await ready.wait()
    assert [row['stage'] for row in trace()] == ['learning_fetch_begin']
    if outcome == 'stale':
        view._initial_epoch += 1
    resume.set()
    await task
    rows = trace()
    if outcome == 'yielded':
        assert [r['stage'] for r in rows] == ['learning_fetch_begin','learning_fetch_end',
                                             'learning_apply_begin','learning_apply_end']
        assert rows[1]['count'] == '2' and rows[3]['count'] == '1'
    else:
        assert [r['stage'] for r in rows] == ['learning_fetch_begin','learning_initial_interrupted']


@pytest.mark.asyncio
async def test_first_library_cards_and_bounded_thumbnail_requests(trace, monkeypatch):
    from fastapi import FastAPI, HTTPException, Request
    from nicegui import Client, ui
    from pixivvault_nicegui.library_media_registry import PinnedLibraryImages
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.services import ApplicationServices

    original_url = PinnedLibraryImages.url
    monkeypatch.setattr(PinnedLibraryImages, 'url',
                        lambda *args: original_url(*args) + '?catalog=demo')
    services = ApplicationServices(120)
    client = Client(ui.page('/_library_trace'))
    try:
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            cards = view.author_grid.props['cards']
            view.render_authors()
        assert len(cards) == 4

        def read(_version, work, *_args):
            if work == cards[1]['representative_id']:
                raise ValueError
            return SimpleNamespace(etag='demo', data=b'', media_type='image/png')

        app = FastAPI()
        register_media_routes(app, SimpleNamespace(get_versioned=read))
        serve = next(route.endpoint for route in app.routes if route.name == 'serve')

        def get(index, method='GET', extra=b''):
            card = cards[index]
            path, _, query = card['src'].partition('?')
            request = Request(dict(type='http', method=method, path=path,
                                   query_string=query.encode() + extra, headers=[]))
            return serve(card['representative_id'], '0', 'thumb', request)

        get(0, 'HEAD')
        get(0, extra=b'-other')
        get(3)
        assert [r['stage'] for r in trace()] == ['library_view_begin', 'library_cards_published']
        assert trace()[1]['visible'] == '4'
        get(0)
        get(0)
        get(2)
        with pytest.raises(HTTPException) as error:
            get(1)
        assert error.value.status_code == 404
        assert [(r['stage'], r['count']) for r in trace()[2:]] == [
            ('library_thumb_' + phase, number)
            for number in ('1', '3', '2') for phase in ('begin', 'end')]
    finally:
        client.delete()
        services.close()


def test_existing_grid_records_changed_aggregate_without_rendering_media(trace):
    from contextlib import nullcontext
    from pixivvault_nicegui.ui import library_view
    view = object.__new__(LibraryView)
    view.services = SimpleNamespace(media_startup=SimpleNamespace(ready=True, background_done=False))
    view.navigation_view = 'downloaded'
    view.search_scope = 'library'
    view.active = True
    view._new_unread_enabled = False
    view.filters = library_view.LibraryFilters()
    view.state = SimpleNamespace(
        snapshot=SimpleNamespace(works=()), visible_authors=(), total_author_count=0, matched_author_count=0,
        filters=view.filters, query='', has_more_authors=False)
    view.author_cards = {}
    view.author_grid = SimpleNamespace(publish=lambda *_a, **_kw: False)
    view._card_urls = nullcontext
    view.pixiv_loading = view.pixiv_error = False
    control = SimpleNamespace(set_text=lambda _: None, set_visibility=lambda _: None)
    view.author_counter = view.empty = view.empty_clear = view.author_more_button = control
    view.render_authors()
    assert [r['stage'] for r in trace()] == ['library_grid_early']
    view.services.media_startup.background_done = True
    view.render_authors()
    view.state.snapshot = SimpleNamespace(works=('hidden-neutral-fixture',))
    view.state.total_author_count = 1
    view.render_authors()
    assert [(r['stage'], r.get('count'), r.get('authors')) for r in trace()] == [
        ('library_grid_early', '0', '0'), ('library_grid_final', '0', '0'),
        ('library_grid_final', '1', '1')]
