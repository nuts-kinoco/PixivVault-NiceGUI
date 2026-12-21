"""Account filtering of the durable bookmark store; no account or media I/O."""

import json

import pytest

from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore


@pytest.fixture
def store(tmp_path):
    result = BookmarkCacheStore(tmp_path)
    try:
        assert result.write('12', '2026-12-12T04:34:00', (), expected_revision=result.revision())
        yield result
    finally:
        result.close()


@pytest.mark.parametrize('requester', ['13', 12, None, b'12'])
def test_different_owner_never_materializes_payload_at_python_boundary(store, requester):
    rows = []

    def observe(cursor, row):
        if tuple(column[0] for column in cursor.description) == ('account', 'fetched_at', 'payload'):
            rows.append(True)  # Count crossings, do not retain data.
        return row

    store._db.row_factory = observe
    assert store.read(requester) is None
    assert rows == []


def test_exact_owner_gets_durable_empty_snapshot(store):
    stamp = '2026-12-12T04:34:00'
    assert store.read('12') == ((), stamp)


def test_sql_owner_match_does_not_accept_mismatched_envelope_owner(store):
    store._db.execute('UPDATE snapshot SET payload=? WHERE id=1',
                      (json.dumps({'account': '13', 'records': []}),))
    with pytest.raises(ValueError, match='bookmark account binding invalid'):
        store.read('12')
