"""DEF-004 re-review: prove the real bootstrap invariant and local path encoding."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlsplit

import pytest

from pixivvault_nicegui.derived_tags import DerivedTagStore
from pixivvault_nicegui.learning_service import LearningService
from pixivvault_nicegui.unread_ledger import UnreadLedger

SPECS = (
    ('d2-new-unread', 'd2-new-unread-v1.sqlite3', 'unread_identity', UnreadLedger),
    ('d2-tag-backfill', 'd2-derived-tags-v1.sqlite3', 'derived_identity', DerivedTagStore),
)


@pytest.mark.parametrize('component,basename,identity,writer', SPECS, ids=['unread', 'tag-backfill'])
async def test_real_bootstrap_commits_identity_to_main_with_open_writer(tmp_path, monkeypatch,
                                                                 component, basename, identity, writer):
    from test_def004_discovery_sidecars import _open

    root = tmp_path / 'discovery'
    actual = sqlite3.connect
    sql = []
    def traced(*args, **kwargs):
        conn = actual(*args, **kwargs)
        if str(args[0]).endswith(basename):
            conn.set_trace_callback(sql.append)
        return conn
    monkeypatch.setattr(sqlite3, 'connect', traced)

    with closing(writer(root / component)) as store:
        db = root / component / basename
        assert sql[0] == 'PRAGMA journal_mode'
        begin = next(i for i, statement in enumerate(sql) if statement.startswith('BEGIN IMMEDIATE'))
        identity_sql = next(i for i, statement in enumerate(sql) if f'INSERT INTO {identity}' in statement)
        commit = next(i for i, statement in enumerate(sql) if statement.strip() == 'COMMIT;')
        assert begin < identity_sql < commit
        assert store._conn.execute('PRAGMA journal_mode').fetchone() == ('delete',)
        assert not db.with_name(basename + '-wal').exists()
        assert not db.with_name(basename + '-shm').exists()
        with closing(actual(db.as_uri() + '?mode=ro&immutable=1', uri=True)) as raw:
            assert raw.execute(f'SELECT count(*) FROM {identity}').fetchone() == (1,)
        signatures = {p.name: p.read_bytes() for p in db.parent.iterdir()}
        await _open(root, reset=True)
        await _open(root)
        assert signatures == {p.name: p.read_bytes() for p in db.parent.iterdir()}
    # Ordinary side-store reopen is independent of the learning store.
    with closing(writer(root / component)) as store:
        assert store._conn.execute('PRAGMA journal_mode').fetchone() == ('delete',)
    await _open(root)


@pytest.mark.skipif(os.name != 'nt', reason='native Windows filesystem spelling')
@pytest.mark.parametrize('storage', ['discovery-sidecar', 'discovery-learning'])
def test_unc_authority_and_escaped_filename_are_never_network_test(storage, monkeypatch):
    from pixivvault_nicegui.discovery_sidecars import UNREAD

    root = Path(r'\\documentation-only\pvshare\Data & #')
    seen = []
    marker = {'instance_id': 'fixture-marker'}
    class Queries:
        def execute(self, sql, _parameters=()):
            if 'sqlite_master' in sql and storage == 'discovery-sidecar':
                return iter((('unread_identity',), ('baselines',), ('seen',)))
            return self
        def fetchone(self):
            return ('table',)
        def fetchall(self):
            return ([(UNREAD.identity,)] if storage == 'discovery-sidecar'
                    else [(1, LearningService._identity_payload(marker))])
        def close(self):
            pass

    def capture(filename, **kwargs):
        assert kwargs == {'uri': True}
        seen.append(filename)
        return Queries()

    # The only interactions are with Windows path strings; no filesystem calls.
    monkeypatch.setattr('pixivvault_nicegui.managed_downloads._safe_path', lambda *_a, **_kw: None)
    monkeypatch.setattr(type(root), 'iterdir', lambda path: iter((path / UNREAD.database,)))
    monkeypatch.setattr(sqlite3, 'connect', capture)
    if storage == 'discovery-sidecar':
        UNREAD.validate(root)
        basename = UNREAD.database
    else:
        basename = 'learning.sqlite3'
        LearningService._validate_database_identity(root / basename, marker)
    uri, = seen
    parsed = urlsplit(uri)
    assert parsed.scheme == 'file' and not parsed.netloc
    assert unquote(parsed.path) == str(Path(r'\\?\UNC\documentation-only\pvshare\Data & #') / basename)
    assert parsed.query == 'mode=ro&immutable=1'


@pytest.mark.parametrize('component,basename,identity,writer', SPECS, ids=['unread', 'tag-backfill'])
async def test_existing_after_bootstrap_wal_mode_is_not_changed(tmp_path, component, basename, identity, writer):
    from test_def004_discovery_sidecars import _open
    from test_def004_discovery_sidecars import _open

    root = tmp_path / 'discovery'
    directory = root / component
    with closing(writer(directory)) as store:
        # Technical perturbation after valid product bootstrap, not a fake owner.
        assert store._conn.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
    with closing(writer(directory)) as reopened:
        assert reopened._conn.execute('PRAGMA journal_mode').fetchone() == ('wal',)
        reopened._conn.execute('PRAGMA wal_autocheckpoint=0')
        reopened._conn.execute('PRAGMA user_version=1702')
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        assert basename + '-wal' in before and basename + '-shm' in before
        await _open(root, reset=True)
        await _open(root)
        assert before == {p.name: p.read_bytes() for p in directory.iterdir()}
        assert reopened._conn.execute('PRAGMA journal_mode').fetchone() == ('wal',)
