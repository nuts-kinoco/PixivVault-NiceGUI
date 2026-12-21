"""Partial bookmark fallback may display rows, never authorize export projection.

Uses existing proper marker creation and discovery, no media, account secrets,
or remote transport. The final enqueue boundary observes admission without jobs.
"""
from pathlib import Path
from threading import Event, RLock
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import services as service_module
from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.save_exports import SaveExports

OWNER = '17'
STAMP = '2026-12-21T09:00:00'
EXISTING = '100'
FRESH_NOVEL = '200'
FRESH_UGOIRA = '300'
AUTHOR = '55'


class LocalReader:
    _verified_identity = OWNER
    _auth_epoch = 1
    _closed = False

    def verify_identity(self):
        pytest.fail('preverified cache may not recheck remote identity')

    def get_bookmarked_works(self, *args, **kwargs):
        pytest.fail('unexpected remote read')

    get_bookmarked_novels = get_bookmarked_works

    def close(self):
        self._closed = True


def metadata(id_, kind, illust_type):
    return RemoteBookmark(id_, kind, 'show', '', AUTHOR, '', (),
                          f'https://i.pximg.net/opaque-reference/{id_}.png', '', 1,
                          illust_type, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('partial', (True, False))
async def test_projection_only_uses_full_rows_or_previously_durable_markers(tmp_path, monkeypatch, partial):
    monkeypatch.setattr(service_module, 'generate_demo_artworks', lambda count: ())
    prefs = tmp_path / 'prefs'
    prefs.mkdir()
    rows = (metadata(FRESH_NOVEL, 'novel', None), metadata(FRESH_UGOIRA, 'illustration', 2))
    store = BookmarkCacheStore(prefs)
    try:
        if partial:
            assert store.write_displayed(OWNER, STAMP, tuple(enumerate(rows)), current=lambda: True)
        else:
            assert store.write(OWNER, STAMP, rows, expected_revision=0)
    finally:
        store.close()

    app = service_module.ApplicationServices(0, live_client=LocalReader(), preferences_root=prefs)
    try:
        assert await app.restore_bookmark_cache(verified_only=True)
        assert len(app.bookmark_remote_snapshot()) == 2 and app.bookmark_snapshot_is_partial is partial

        # Call real marker creation and the real scan; substitute only the
        # local media inventory and resulting job admission. No exporter
        # threads or format-specific media resources are created.
        exporter = SaveExports.__new__(SaveExports)
        exporter.s = app
        exporter.root = tmp_path / 'export-markers'
        exporter.root.mkdir()
        exporter.account = OWNER
        exporter.stop = Event()
        exporter.lock = RLock()
        exporter._account_lock = RLock()
        exporter._scan_error = lambda key, error: pytest.fail(f'unexpected scan failure: {type(error).__name__}')
        app.novel_jobs = SimpleNamespace(current=lambda *_: object())
        app.ugoira = SimpleNamespace(current=lambda *_: object())
        admitted = []
        exporter.enqueue_media = lambda kind, wid, fmt, author, **kwargs: admitted.append((kind, wid))
        exporter.remember_bookmark('novel', EXISTING, AUTHOR)
        metadata_before = {f.name: f.read_bytes() for f in Path(exporter.root).glob('*.bookmark.json')}
        assert len(metadata_before) == 1
        exporter._scan_media_batch(SimpleNamespace(pending=frozenset()))
        markers = {f.name: f.read_bytes() for f in Path(exporter.root).glob('*.bookmark.json')}
        print(f'partial={partial} before={len(metadata_before)} after={len(markers)} admitted={sorted(admitted)!r}')
        if partial:
            assert markers == metadata_before and admitted == [('novel', EXISTING)]
        else:
            assert len(markers) == 3 and all(markers[name] == payload for name, payload in metadata_before.items())
            assert set(admitted) == {('novel', EXISTING), ('novel', FRESH_NOVEL), ('ugoira', FRESH_UGOIRA)}
    finally:
        app.novel_jobs = None
        app.ugoira = None
        app.close()
