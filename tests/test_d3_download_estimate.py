"""D3 uses published metadata, including on a stopped or unverified profile."""

from types import SimpleNamespace

from pixivvault_nicegui.download_estimate import DownloadEstimator, EstimateSelection, EstimateSources
from pixivvault_nicegui.managed_downloads import ManagedReceiptSnapshot, UnreadableManagedWork
from test_managed_download_view import record


def test_mixed_distinct_selected_works_use_only_published_proofs():
    saved, pending, corrupt, new = (record(wid) for wid in range(1, 5))
    animation, novel = record(5, illustration_type=2), record(6, kind='novel')
    catalog = ManagedReceiptSnapshot(
        (('receipt', {'work_id': '1', 'author_id': '11', 'page_count': 2}, 'digest'),),
        {'1': (0, 1)}, {}, 'catalog', (UnreadableManagedWork('3', '破損', None),),
    )
    library = SimpleNamespace(works=(SimpleNamespace(work_id='2', author_id='11', work_type='illustration'),))
    records = (saved, pending, corrupt, new, animation, novel, saved)
    selection = EstimateSelection(works=records)
    estimator = DownloadEstimator()
    ready = EstimateSources(catalog, library, records, complete_artworks=True)
    estimate = estimator.calculate(selection, ready)
    assert (estimate.known, estimate.verified, estimate.unknown, estimate.new) == (6, 1, 4, 1)
    assert estimate.complete_selection and estimate.list_requests is None
    assert estimator.calculate(selection, ready) is estimate

    before_verification = EstimateSources(bookmarks=records)
    changed = estimator.calculate(selection, before_verification)
    assert (changed.known, changed.verified, changed.unknown, changed.new) == (6, 0, 6, 0)

    authors = EstimateSelection(authors=('11', '11'), target_type='illust')
    result = estimator.calculate(authors, ready)
    assert (result.authors, result.known, result.list_requests) == (1, 5, 1)
    assert not result.complete_selection
