"""DEF-004: real empty learning storage, only mechanical side-store metadata."""
import asyncio
from contextlib import closing
import os
import sqlite3
from threading import Event

from nicegui import Client, core, ui
import pytest

from pixivvault_nicegui import derived_tags, unread_ledger
from pixivvault_nicegui.derived_tags import DerivedTagStore
from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.learning_service import LearningService
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.unread_ledger import UnreadLedger
from z_learning_support_20261118 import FakeServices

UNREAD = ('d2-new-unread', 'd2-new-unread-v1.sqlite3', UnreadLedger)
TAGS = ('d2-tag-backfill', 'd2-derived-tags-v1.sqlite3', DerivedTagStore)


class Offline:
    def __getattr__(self, name):
        raise AttributeError(name)


def _make_store(root, spec):
    child, database, store_type = spec
    store = store_type(root / child)
    store.close()
    return root / child / database


async def _open(root, *, reset=False):
    service = DiscoveryLearningService(root, Offline())
    try:
        snapshot = await service.open_session()
        assert not service.artworks and not snapshot.judged_ids
        if reset:
            await service.reset_learning()
    finally:
        await asyncio.to_thread(service.close)


@pytest.mark.parametrize('spec,module', [(UNREAD, unread_ledger), (TAGS, derived_tags)], ids=['unread', 'tags'])
async def test_learning_during_first_sidecar_bootstrap(tmp_path, monkeypatch, spec, module):
    root = tmp_path / 'discovery'
    connected, validating, validated = Event(), Event(), Event()
    bootstrap = module.require_main_bootstrap
    validate = DiscoveryLearningService._validate_sidecar

    def pause_before_schema(conn):
        bootstrap(conn)
        connected.set()
        assert validating.wait(5)
        # Give an unsynchronized reader time to finish against the empty file.
        # A synchronized reader waits here for the writer to commit instead.
        validated.wait(.5)

    def observe_validation(service, entry):
        if entry.name != spec[0]:
            return validate(service, entry)
        validating.set()
        try:
            return validate(service, entry)
        finally:
            validated.set()

    monkeypatch.setattr(module, 'require_main_bootstrap', pause_before_schema)
    monkeypatch.setattr(DiscoveryLearningService, '_validate_sidecar', observe_validation)
    writer = asyncio.create_task(asyncio.to_thread(_make_store, root, spec))
    try:
        assert await asyncio.to_thread(connected.wait, 5)
        await _open(root)
        assert validated.is_set()
    finally:
        await writer


@pytest.mark.parametrize('spec,module', [(UNREAD, unread_ledger), (TAGS, derived_tags)], ids=['unread', 'tags'])
async def test_learning_rejects_failed_sidecar_bootstrap(tmp_path, monkeypatch, spec, module):
    def fail_before_schema(conn):
        raise sqlite3.OperationalError('bootstrap interrupted')

    root = tmp_path / 'discovery'
    monkeypatch.setattr(module, 'require_main_bootstrap', fail_before_schema)
    expected = 'not an unread store' if spec is UNREAD else 'not a derived tag store'
    with pytest.raises(ValueError, match=expected):
        _make_store(root, spec)
    with pytest.raises(ValueError, match='discovery sidecar identity or schema mismatch'):
        await _open(root)
    assert (root / spec[0] / spec[1]).read_bytes() == b''


@pytest.mark.parametrize('specs', [(UNREAD,), (TAGS,), (UNREAD, TAGS)], ids=['unread', 'tags', 'both'])
@pytest.mark.parametrize('reset', [False, True])
async def test_learning_cold_reopen_with_owned_components(tmp_path, specs, reset):
    root = tmp_path / 'discovery'
    await _open(root)
    paths = [_make_store(root, spec) for spec in specs]
    before = [p.read_bytes() for p in paths]
    await _open(root, reset=reset)
    await _open(root)
    assert [p.read_bytes() for p in paths] == before


async def test_first_learning_open_with_preexisting_owned_components(tmp_path):
    root = tmp_path / 'discovery'
    unread = UnreadLedger(root / UNREAD[0])
    # A baseline without any works, filenames, or account data from the product.
    assert unread.initialize('offline-probe', (), (), fully_verified=True)
    unread.close()
    tags = _make_store(root, TAGS)
    # Technical metadata, not a synthetic work or a tag prediction.
    with closing(sqlite3.connect(tags)) as conn, conn:
        conn.execute('PRAGMA user_version=804')
    signatures = [(root / UNREAD[0] / UNREAD[1]).read_bytes(), tags.read_bytes()]
    await _open(root, reset=True)
    await _open(root)
    assert signatures == [(root / UNREAD[0] / UNREAD[1]).read_bytes(), tags.read_bytes()]
    unread = UnreadLedger(root / UNREAD[0])
    try:
        assert unread.initialized('offline-probe')
    finally:
        unread.close()
    with closing(sqlite3.connect(tags.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (804,)
        assert conn.execute('SELECT count(*) FROM predictions').fetchone() == (0,)


@pytest.mark.parametrize('scenario', ['unknown-directory', 'unknown-file', 'unknown-namespace',
                                      'expected-name-file', 'empty', 'nested-unknown', 'foreign-db',
                                      'duplicate-identity', 'nested-hardlink', 'journal-hardlink'])
async def test_learning_rejects_unknown_or_unowned_files(tmp_path, scenario):
    root = tmp_path / 'discovery'
    await _open(root)
    sidecar = root / UNREAD[0]
    if scenario == 'unknown-directory':
        (root / 'd3-unknown').mkdir()
    elif scenario == 'unknown-file':
        (root / 'unowned.txt').touch()
    elif scenario == 'unknown-namespace':
        (root / 'd4-tag-backfill').mkdir()
    elif scenario == 'expected-name-file':
        sidecar.touch()
    elif scenario == 'empty':
        sidecar.mkdir()
    elif scenario == 'foreign-db':
        sidecar.mkdir()
        with closing(sqlite3.connect(sidecar / UNREAD[1])) as conn, conn:
            conn.execute('CREATE TABLE unrelated (id integer)')
    else:
        db = _make_store(root, UNREAD)
        if scenario == 'nested-unknown':
            (sidecar / 'unowned.txt').touch()
        elif scenario == 'duplicate-identity':
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute('INSERT INTO unread_identity SELECT kind FROM unread_identity')
        elif scenario == 'journal-hardlink':
            unrelated = tmp_path / 'unowned'
            unrelated.touch()
            os.link(unrelated, db.with_name(db.name + '-journal'))
        else:
            os.link(db, tmp_path / 'outside-link.sqlite3')
    with pytest.raises(ValueError):
        await _open(root)


async def test_owned_namespace_does_not_relax_synthetic_learning(tmp_path):
    root = tmp_path / 'learning'
    svc = LearningService(root, ())
    try:
        await svc.open_session()
    finally:
        await asyncio.to_thread(svc.close)
    _make_store(root, UNREAD)
    svc = LearningService(root, ())
    try:
        with pytest.raises(ValueError, match='unmanaged or linked'):
            await svc.open_session()
    finally:
        await asyncio.to_thread(svc.close)


async def test_view_reset_reopen_displays_enabled_exploration(tmp_path, monkeypatch):
    root = tmp_path / 'discovery'
    await _open(root, reset=True)
    _make_store(root, UNREAD)
    _make_store(root, TAGS)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    service = DiscoveryLearningService(root, Offline())
    # NiceGUI handlers, in-process only; no server, browser, network, or works.
    client = Client(ui.page('/_def004_local'))
    try:
        with client:
            view = LearningView(FakeServices(service))
            view._initial_done = True
            view.set_active(True)
            async with asyncio.timeout(5):
                while view._storage_busy:
                    await asyncio.sleep(.01)
            assert view._storage_ready, view.status.text
            header = next(element for element in view.root.descendants()
                          if element.props.get('data-testid') == 'discovery-settings-open')
            assert header.enabled
            await view.toggle_discovery_settings()
            assert view.settings_panel.visible
    finally:
        if 'view' in locals():
            view.close()
        client.delete()
        await asyncio.to_thread(service.close)


async def test_redirected_component_rejected_before_sqlite(tmp_path):
    root = tmp_path / 'discovery'
    await _open(root)
    actual = tmp_path / 'elsewhere'
    db = _make_store(actual, UNREAD)
    try:
        (root / UNREAD[0]).symlink_to(db.parent, target_is_directory=True)
    except OSError as exc:
        if os.name != 'nt' or exc.winerror != 1314:
            raise
        # Windows junctions need no symbolic-link privilege.
        import subprocess
        subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(root / UNREAD[0]), str(db.parent)],
                       check=True, capture_output=True)
    before = db.read_bytes()
    with pytest.raises(ValueError):
        await _open(root)
    assert db.read_bytes() == before


async def test_valid_legacy_journaling_is_not_changed_by_learning(tmp_path):
    root = tmp_path / 'discovery'
    await _open(root)
    tagdb = _make_store(root, TAGS)
    with closing(sqlite3.connect(tagdb)) as conn:
        assert conn.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute('PRAGMA user_version=804')
        expected = {p.name: p.read_bytes() for p in tagdb.parent.iterdir()}
        assert tagdb.name + '-wal' in expected
        await _open(root, reset=True)
        assert {p.name: p.read_bytes() for p in tagdb.parent.iterdir()} == expected
        assert conn.execute('PRAGMA user_version').fetchone() == (804,)
