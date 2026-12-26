from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.library_state import LibraryState
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from test_managed_download_catalog import FakeWriter
from test_borrow_viewer_stage2 import FakeVault, ViewerRead


def test_original_zip_age_is_unknown_and_stays_listed_like_the_original_filter():
    writer = FakeWriter()
    _, receipt, digest = writer.rows[0]
    writer.rows[0] = ('author-zip/work-1-' + '1' * 32 + '/receipt.json', receipt, digest)
    writer.rows[1][1]['author_id'] = '10'
    snapshot, catalog, _ = build_managed_library(writer)
    try:
        assert catalog.artwork_for('1').x_restrict is None
        state = LibraryState(snapshot)
        state.set_filters(LibraryFilters(include_r18=False))
        assert sorted(a.author_id for a in state.visible_authors) == sorted({w.author_id for w in snapshot.works})
    finally:
        catalog.close()


def test_original_zip_unknown_age_allows_borrowed_restricted_detail_fallback():
    writer = FakeWriter()
    _, receipt, digest = writer.rows[0]
    receipt.update(work_id='101', author_id='202')
    writer.rows = [('author-zip/work-101-' + '1' * 32 + '/receipt.json', receipt, digest)]
    _, catalog, _ = build_managed_library(writer)
    try:
        vault = FakeVault()
        vault.public_illust = lambda work, **kw: {'id': work, 'isMasked': True}
        art = catalog.artwork_for('101')
        detail = ViewerRead(vault, object(), art.work_id, art.author_id, restriction=art.x_restrict).details()
        assert detail['description'] == 'restricted'
        assert vault.calls == [('app', '101')]
    finally:
        catalog.close()
