"""C15: only classified scalar records, read-only DB fixtures and empty storage roots."""

import json
from types import SimpleNamespace as NS
import pytest
from pixivvault_nicegui.models import Artwork


def native_owner(parent):
    from pixivvault_nicegui.native_profile import (
        STORAGE_FOLDER,
        STORAGE_MARKER,
        STORAGE_IDENTITY,
        ROOT_NAMES,
    )
    from pixivvault_nicegui.managed_downloads import MARKER, IDENTITY
    from pixivvault_nicegui.fs_paths import native_io_path

    area = native_io_path(parent / STORAGE_FOLDER)
    root = area / ROOT_NAMES["pixiv_download_root"]
    root.mkdir(parents=True)
    (area / STORAGE_MARKER).write_bytes(STORAGE_IDENTITY)
    (root / MARKER).write_text(json.dumps(IDENTITY))
    return NS(root=root, closed=False)


def test_compatible_observation_never_adds_an_item_to_managed_root(tmp_path):
    from pixivvault_nicegui.saved_ai_metadata import record_observation, _read_owner

    owner = native_owner(tmp_path)
    before = sorted(x.name for x in owner.root.iterdir())
    key = ("101", "a" * 64)
    record_observation(owner, *key, 2)
    assert sorted(x.name for x in owner.root.iterdir()) == before
    assert _read_owner(owner, [key]) == {key: 2}


@pytest.mark.parametrize("fault", ["empty", "corrupt", "missing-table", "denied", "wal"])
def test_ai_observation_survives_unusable_independent_db(tmp_path, monkeypatch, fault):
    import sqlite3
    from pixivvault_nicegui import saved_ai_metadata as sm

    owner = native_owner(tmp_path)
    key = ("101", "a" * 64)
    sm.record_observation(owner, *key, 2)
    db = owner.root / ".pixivvault-managed-metadata.sqlite3"
    if fault == "empty":
        db.touch()
    elif fault == "corrupt":
        db.write_bytes(b"not a database")
    elif fault == "missing-table":
        with sqlite3.connect(db) as c:
            c.execute("CREATE TABLE other(value)")
    elif fault == "denied":
        db.touch()
        orig = sm._safe_db_path if hasattr(sm, "_safe_db_path") else None
        if orig:
            monkeypatch.setattr(
                sm, "_safe_db_path", lambda *a: (_ for _ in ()).throw(PermissionError())
            )
        else:
            monkeypatch.setattr(
                sqlite3, "connect", lambda *a, **k: (_ for _ in ()).throw(PermissionError())
            )
    else:
        db.touch()
        (db.parent / (db.name + "-wal")).write_bytes(b"pending")
    assert sm._read_owner(owner, [key]) == {key: 2}


def db_value(owner, key, value, *, body_digest=None, proof=None):
    import hashlib, sqlite3
    from pixivvault_nicegui.metadata_ledger import _safe_metadata

    db = owner.root / ".pixivvault-managed-metadata.sqlite3"
    raw = _safe_metadata({"ai_type": value, "bookmark_count": 0})
    cn = sqlite3.connect(db)
    try:
        cn.execute("CREATE TABLE IF NOT EXISTS metadata (work_id,base_sha,state,json_body,json_sha)")
        cn.execute(
            "INSERT INTO metadata VALUES(?,?,?,?,?)",
            (key[0], proof or key[1], "done", raw, body_digest or hashlib.sha256(raw).hexdigest()),
        )
        cn.commit()
    finally:
        cn.close()


@pytest.mark.parametrize(
    "obs,db,expected", [(None, 2, 2), (2, None, 2), (2, 1, 1), (0, 2, 2), (None, None, None)]
)
def test_ai_sources_are_independent_and_verified_db_wins(tmp_path, obs, db, expected):
    from pixivvault_nicegui import saved_ai_metadata as sm

    o = native_owner(tmp_path)
    key = ("101", "a" * 64)
    if obs is not None:
        sm.record_observation(o, *key, obs)
    if db is not None:
        db_value(o, key, db)
    if obs is None:
        # An unreadable/unowned observation store is unrelated to legitimate DB facts.
        (o.root.parent / sm._PRIVATE).mkdir()
    assert sm._read_owner(o, [key]).get(key) == expected
    assert sm._read_owner(o, [(key[0], "b" * 64)]) == {}


def test_ai_ledger_fails_once_per_read_pass_then_uses_other_source(tmp_path, monkeypatch):
    from pixivvault_nicegui import saved_ai_metadata as sm
    import sqlite3

    o = native_owner(tmp_path)
    keys = [(str(201 + n), f"{n:064x}") for n in range(4)]
    for k in keys:
        sm.record_observation(o, *k, 2)
    (o.root / ".pixivvault-managed-metadata.sqlite3").touch()
    attempted = []

    def inaccessible(*args, **kw):
        attempted.append(1)
        raise sqlite3.OperationalError()

    monkeypatch.setattr(sm.sqlite3, "connect", inaccessible)
    assert sm._read_owner(o, keys) == dict.fromkeys(keys, 2) and attempted == [1]


def test_moved_and_retained_storage_use_bound_observations_and_do_not_transfer_them(tmp_path):
    import shutil
    from pixivvault_nicegui import saved_ai_metadata as sm
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.managed_download_requests import ManagedDownloadRequests
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark

    src = native_owner(tmp_path / "prior")
    key = ("101", "a" * 64)
    sm.record_observation(src, *key, 2)
    # Metadata only: old wire format plus its separate ancillary intent.
    req = RemoteBookmark("101", "illustration", "show", "", "1", "", (), "", "", 1, 0, 0, ai_type=2)
    q = ManagedDownloadRequests(src.root)
    q.store("op", req)
    old_root_members = sorted(p.name for p in src.root.iterdir())
    relocated = tmp_path / "relocated"
    shutil.copytree(src.root.parent.parent, relocated)
    dest = NS(root=relocated / src.root.parent.name / src.root.name, closed=False)
    own_other = native_owner(tmp_path / "unrelated")
    for o in (src, dest):
        rows = [("outputs/scalar/receipt.json", {"work_id": key[0]}, key[1])]
        from pixivvault_nicegui.native_saved_artworks import _PinnedArtworkRoutes

        routed = _PinnedArtworkRoutes({key[0]: o}, {(rows[0][0], key[1]): o}, {})
        flags = sm.read_ai_types(routed, rows)
        assert flags == {key: 2} and not LibraryFilters(exclude_ai=True).matches_artwork(
            Artwork(key[0], "", "", ai_type=flags[key])
        )
        assert ManagedDownloadRequests(o.root, readonly=True).load("op").ai_type == 2
        assert sorted(p.name for p in o.root.iterdir()) == old_root_members
    assert sm._read_owner(own_other, [key]) == {}
    # Copying a fact alone into an unrelated marker scope is not provenance.
    sm.record_observation(own_other, "102", "b" * 64, 1)
    sf, _ = sm._observation_store(src, key[1])
    df, _ = sm._observation_store(own_other, key[1])
    shutil.copyfile(sf / key[1], df / key[1])
    assert sm._read_owner(own_other, [key]) == {}


def test_windows_bounds_use_utf16_units_include_nul_and_never_issue_an_overlength_io(tmp_path):
    from pixivvault_nicegui import saved_ai_metadata as sm

    root = tmp_path / ("a" * 120) / ("b" * 120)
    o = native_owner(root)
    key = ("101", "a" * 64)
    sm.record_observation(o, *key, 2)
    store, _ = sm._observation_store(o, key[1])
    assert len(str(store)) > 260 and sm._read_owner(o, [key]) == {key: 2}

    # Encoded path boundary; no file is created at or past the NT path cap.
    origin = sm.native_io_path(root)
    p = origin
    while len(str(p).encode("utf-16-le")) // 2 + 257 < 32766:
        p = p / ("q" * 254)
    rest = 32766 - len(str(p).encode("utf-16-le")) // 2 - 1
    if rest > 255:
        p = p / "q"
        rest -= 2
    p = p / ("r" * rest)
    assert len(str(sm._bounded(p)).encode("utf-16-le")) // 2 == 32766
    with pytest.raises(ValueError):
        sm._bounded(p / "z")
    with pytest.raises(ValueError):
        sm._bounded(origin / ("😀" * 128))


@pytest.mark.parametrize("kind", ["standalone", "missing_native_marker", "wrong_native_marker"])
def test_unowned_parent_never_gets_ancillary_writes(tmp_path, kind):
    from pixivvault_nicegui import saved_ai_metadata as sm
    from pixivvault_nicegui.native_profile import STORAGE_MARKER

    owner = native_owner(tmp_path)
    if kind == "standalone":
        owner = NS(root=tmp_path / "ordinary", closed=False)
    else:
        marker = owner.root.parent / STORAGE_MARKER
        if kind == "missing_native_marker":
            marker.rename(marker.with_suffix(".bak"))
        else:
            marker.write_text("foreign")
    sm.record_observation(owner, "101", "a" * 64, 2)
    assert not (owner.root.parent / sm._PRIVATE).exists()


def test_damaged_or_wrong_receipt_db_proof_does_not_erase_valid_observation(tmp_path):
    from pixivvault_nicegui import saved_ai_metadata as sm

    o = native_owner(tmp_path)
    key = ("101", "d" * 64)
    sm.record_observation(o, *key, 2)
    db_value(o, key, 1, body_digest="0" * 64)
    assert sm._read_owner(o, [key]) == {key: 2}
    assert sm._read_owner(o, [(key[0], "9" * 64)]) == {}


def test_legacy_facts_read_only_on_initialized_root_and_never_created_or_repaired(tmp_path):
    from pixivvault_nicegui import saved_ai_metadata as sm
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads

    o = native_owner(tmp_path / "initialized")
    writer = ManagedPixivDownloads(o.root, NS(), resolve_record=lambda wid: None)
    key = ("101", "b" * 64)
    try:
        old = o.root / sm._FOLDER
        old.mkdir()
        (old / "OWNER").write_bytes(sm._OWNER)
        legacy = old / key[1]
        legacy.write_bytes(f"{key[0]}:{key[1]}:2".encode("ascii"))
        original = legacy.read_bytes()
        assert sm._read_owner(writer, [key]) == {key: 2}
        sm.record_observation(writer, *key, 1)
        assert sm._read_owner(writer, [key]) == {key: 1} and legacy.read_bytes() == original
    finally:
        writer.close()
    o = native_owner(tmp_path / "uninitialized")
    old = o.root / sm._FOLDER
    old.mkdir()
    (old / "OWNER").write_bytes(sm._OWNER)
    (old / key[1]).write_bytes(original)
    assert sm._read_owner(o, [key]) == {}
    assert (old / key[1]).read_bytes() == original and not (o.root / "active-generations.json").exists()


def test_queued_classification_never_crosses_changed_operation_or_request_metadata(tmp_path):
    from pixivvault_nicegui import saved_ai_metadata as sm

    o = native_owner(tmp_path)
    a = {"remote_id": "101", "page_count": 5}
    sm.record_intent_ai(o, "first", a, "101", 2)
    assert sm.read_intent_ai(o, "first", a, "101") == 2
    assert sm.read_intent_ai(o, "second", a, "101") is None
    assert sm.read_intent_ai(o, "first", dict(a, page_count=6), "101") is None

def test_initial_marker_failure_does_not_block_later_observations(tmp_path, monkeypatch):
    from pixivvault_nicegui import saved_ai_metadata as sm, managed_downloads as md

    owner = native_owner(tmp_path)
    key = ("101", "a" * 64)
    write = md._write
    def fail_marker(path, data):
        if path.name == "id":
            raise OSError("disk full")
        return write(path, data)
    monkeypatch.setattr(md, "_write", fail_marker)
    sm.record_observation(owner, *key, 2)
    monkeypatch.setattr(md, "_write", write)
    sm.record_observation(owner, *key, 2)
    assert sm._read_owner(owner, [key]) == {key: 2}

def test_committed_ai_remains_visible_during_other_metadata_write(tmp_path):
    import sqlite3
    from pixivvault_nicegui import saved_ai_metadata as sm
    from pixivvault_nicegui.library_filters import LibraryFilters

    owner = native_owner(tmp_path)
    key = ("101", "a" * 64)
    db_value(owner, key, 2)
    writer = sqlite3.connect(owner.root / ".pixivvault-managed-metadata.sqlite3")
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE metadata SET state='pending' WHERE work_id=?", (key[0],))
        found = sm._read_owner(owner, [key])
        assert found[key] == 2
        assert not LibraryFilters(exclude_ai=True).matches_artwork(Artwork(key[0], "", "", ai_type=found[key]))
    finally:
        writer.rollback()
        writer.close()
