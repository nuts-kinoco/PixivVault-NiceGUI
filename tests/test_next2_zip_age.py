from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.library_state import LibraryState
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.models import Artwork
from test_managed_download_catalog import FakeWriter
from test_borrow_viewer_stage2 import FakeVault, ViewerRead


def test_original_zip_unknown_age_is_not_all_ages_and_is_excluded_from_all_ages_filter():
    writer = FakeWriter()
    _, receipt, digest = writer.rows[0]
    writer.rows[0] = ('author-zip/work-1-' + '1' * 32 + '/receipt.json', receipt, digest)
    writer.rows[1][1]['author_id'] = '10'
    snapshot, catalog, _ = build_managed_library(writer)
    try:
        assert catalog.artwork_for('1').x_restrict is None
        state = LibraryState(snapshot)
        state.set_filters(LibraryFilters(include_r18=False))
        assert [a.author_id for a in state.visible_authors] == ['10']
    finally:
        catalog.close()


def test_all_ages_filter_keeps_restricted_and_unknown_out_of_author_thumbnail_and_pages():
    works = tuple(LibraryWork(Artwork(str(i), 'work', 'author', author_id='9', x_restrict=age), '9',
                              last_backup=f'2026-01-0{i}')
                  for i, age in [(1, 0), (2, 1), (3, None)])
    state = LibraryState(LibrarySnapshot(works))
    state.set_filters(LibraryFilters(include_r18=False))
    assert state.visible_authors[0].representative.work_id == '1'
    assert state.open_author('9')
    assert [page.work.work_id for page in state.visible_pages] == ['1']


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
