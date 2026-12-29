"""Read-only sparse originals contain physical page identity, not receipts."""
import pytest
from types import SimpleNamespace
from pixivvault_nicegui import sparse_display as sd
from pixivvault_nicegui.author_zip_catalog import Store, _pages, _rows


def test_sparse_is_separate_and_never_compacts_physical_page():
    store = Store("author(456)", None, "author", "2026-12-29T00:00:00+00:00")
    groups = _pages([("work(123)_1.png", 10, (10,)), ("work(123)_3.png", 10, (30,))], store, ())
    assert _rows("456", groups) == {}
    assert [(row.physical_page, row.name) for row in sd.rows("456", groups)["123"].pages] == [
        (0, "work(123)_1.png"), (2, "work(123)_3.png")
    ]


def test_sparse_guard_uses_actual_page_and_rejects_author_or_replaced_snapshot():
    store = Store("author(456)", None, "author", "2026-12-29T00:00:00+00:00")
    groups = _pages([("work(123)_1.png", 10, (10,)), ("work(123)_3.png", 10, (30,))], store, ())
    entry = sd.rows("456", groups)["123"]
    checked = []
    storage = SimpleNamespace(sparse_display={"123": entry}, external={}, author_held=lambda author: False,
                              _check=lambda: None)
    owner = SimpleNamespace(closed=False, author_storage=storage,
                            _generations=SimpleNamespace(
                                state_snapshot=lambda recover=False: {"entries": {}, "operations": {}, "exclusions": {}},
                                assert_page_visible=lambda wid, physical, recover=False: checked.append((wid, physical)),
                            ), legacy_quarantine=SimpleNamespace(excluded_pages=lambda wid, recover=False: {2}))
    assert sd.checked_page(owner, entry, 0).physical_page == 0
    with pytest.raises(ValueError):
        sd.checked_page(owner, entry, 1)
    assert checked == [("123", 0), ("123", 2)]
    storage.author_held = lambda author: author == "456"
    with pytest.raises(ValueError):
        sd.checked_page(owner, entry, 0)
    storage.author_held = lambda author: False
    storage.sparse_display = {}
    with pytest.raises(ValueError):
        sd.checked_page(owner, entry, 0)


def test_projection_only_and_existing_catalog_are_distinct(monkeypatch):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibrarySnapshot
    from pixivvault_nicegui.local_media_adapter import MediaMissing

    store = Store("author(456)", None, "author", "2026-12-29T00:00:00+00:00")
    physical = _pages([("work(123)_1.png", 10, (10,)), ("work(123)_3.png", 10, (30,))], store, ())
    work = sd.rows("456", physical)["123"]
    storage = SimpleNamespace(sparse_display={"123": work}, external={},
                              author_held=lambda aid: False, _check=lambda: None)
    owner = SimpleNamespace(closed=False, author_storage=storage, legacy_quarantine=None,
                            _generations=SimpleNamespace(
                                state_snapshot=lambda recover=False: {"entries": {}},
                                assert_page_visible=lambda wid, physical, recover=False: None))
    normal = SimpleNamespace(works={}, source_pages={}, close=lambda: None, receipts=())
    def unavailable(*args):
        raise MediaMissing("no fixture image")
    registry = LibraryImageRegistry(SimpleNamespace(works={}, close=lambda: None, url=unavailable))
    registry.publish(normal, None)
    base = registry.acquire()
    snapshot, provider = sd.augment(LibrarySnapshot(()), normal, [("123", owner, work)])
    projection = registry.acquire_local_projection(base, provider)
    try:
        assert snapshot.work_for_id("123").display_only_pages == (0, 2)
        assert not base.can_open("123")
        assert projection.can_open("123")
        owner.legacy_quarantine = SimpleNamespace(excluded_pages=lambda wid, recover=False: {0})
        assert projection.can_open("123")  # The other physical page is still available.
        assert projection.url("123", 0, "thumb") == ""
        assert projection.url("123", 1, "view").startswith("/media/123/1/")
        owner.legacy_quarantine = None
        assert not projection.is_saved_still_thumbnail("123")
        assert not projection.can_open_external("123")
        assert not projection.supports_original("123")
        assert projection.source_page_identity("123", 1) is None
        assert normal.receipts == () and storage.external == {}
        with pytest.raises(MediaMissing):
            provider.get("123", 1, "original")
        calls = []
        monkeypatch.setattr(sd, "read_page", lambda who, src, page, variant, **kwargs: calls.append(
            sd.checked_page(who, src, page).physical_page) or object())
        assert provider.get("123", 1, "view") is not None
        assert calls == [2]
        owner._generations.state_snapshot = lambda recover=False: {"entries": {"123": object()}}
        with pytest.raises(MediaMissing):
            provider.get("123", 1, "view")
    finally:
        projection.close()
        base.close()
        registry.close()


def test_incomplete_physical_binding_before_after_proof(monkeypatch):
    from pixivvault_nicegui import author_zip_catalog as az
    from pixivvault_nicegui import image_original

    store = Store("author(456)", None, "author", "2026-12-29T00:00:00+00:00")
    entry = sd.rows("456", _pages([("work(123)_1.png", 1, (1,)), ("work(123)_3.png", 1, (3,))], store, ()))["123"]
    storage = SimpleNamespace(sparse_display={"123": entry}, external={},
                              author_held=lambda _: False, _check=lambda: None)
    owner = SimpleNamespace(closed=False, author_storage=storage, legacy_quarantine=None,
                            _generations=SimpleNamespace(state_snapshot=lambda recover=False: {"entries": {}},
                                assert_page_visible=lambda wid, physical, recover=False: None))

    def replace_after_open(_storage, binding, index, meta):
        assert index == 0 and binding.names == ("work(123)_3.png",)
        binding.proofs[0] = {"sha256": "f" * 64, "width": 1, "height": 1}
        storage.sparse_display = {}
        return b"x"

    monkeypatch.setattr(az, "read", replace_after_open)
    monkeypatch.setattr(image_original, "verified_view_blob", lambda *a, **kw: object())
    with pytest.raises(ValueError):
        sd.read_page(owner, entry, 1, "view")
    assert storage.external == {}


def test_existing_viewer_counter_uses_original_ordinal():
    from pixivvault_nicegui.library_models import LibrarySnapshot
    from pixivvault_nicegui.ui.library_view import LibraryView

    src = Store("author(456)", None, "author", "2026-12-29T00:00:00+00:00")
    shown = sd.rows("456", _pages([("work(123)_1.png", 1, (1,)), ("work(123)_4.png", 1, (4,))], src, ()))["123"]
    work = shown.library_work()
    calls = []
    view = LibraryView.__new__(LibraryView)
    view.state = SimpleNamespace(snapshot=LibrarySnapshot((work,)))
    view._viewer_state = SimpleNamespace(selected_artwork=work.artwork)
    view._shown_spread = lambda: (1,)
    view._viewer_reading_position = lambda: None
    view.viewer = SimpleNamespace(set_page_position=lambda *args: calls.append(args))
    assert view._viewer_display_only("123")
    LibraryView._sync_page_position(view)
    assert calls == [((3,), 4, None)]


def test_candidate_ambiguous_or_reserved_rows_are_not_in_projection():
    from pixivvault_nicegui.library_models import LibrarySnapshot
    src = Store("author(456)", None, "author", "2026-12-29T00:00:00+00:00")
    work = sd.rows("456", _pages([("work(123)_2.png", 1, (1,))], src, ()))["123"]
    for normal in (SimpleNamespace(works={}, source_pages={"123": ()}),
                   SimpleNamespace(works={}, unreadable_works=(SimpleNamespace(work_id="123"),))):
        base = LibrarySnapshot(())
        snapshot, provider = sd.augment(base, normal, [("123", object(), work)])
        assert snapshot is base and provider is normal


def test_sparse_overlay_borrows_an_active_partial_pin_only():
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibrarySnapshot
    from pixivvault_nicegui.services import ApplicationServices

    src = Store("author(456)", None, "author", "2026-12-29T00:00:00+00:00")
    work = sd.rows("456", _pages([("work(123)_2.png", 1, (1,))], src, ()))["123"]
    normal = SimpleNamespace(works={}, source_pages={}, close=lambda: None)
    registry = LibraryImageRegistry(SimpleNamespace(works={}, close=lambda: None))
    registry.publish(normal, None)
    base = registry.acquire()
    partial = SimpleNamespace(complete_catalog=normal, works={}, source_pages={}, close=lambda: None)
    pin = registry.acquire_local_projection(base, partial)
    storage = SimpleNamespace(sparse_display={"123": work})
    services = SimpleNamespace(images=registry, managed_downloads=SimpleNamespace(author_storage=storage))
    snapshot = LibrarySnapshot(())
    visible, overlay = ApplicationServices.library_sparse_snapshot(services, snapshot, pin)
    try:
        assert visible.work_for_id("123").display_only_pages == (1,)
        assert snapshot.works == () and normal.works == {} and pin.closed
        assert overlay.shelf_is_current()
        registry.publish(SimpleNamespace(works={}, close=lambda: None), None)
        assert not overlay.shelf_is_current()
    finally:
        overlay.close()
        base.close()
        registry.close()
