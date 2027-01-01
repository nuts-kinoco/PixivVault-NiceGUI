"""D3 uses published metadata, including on a stopped or unverified profile."""
from dataclasses import replace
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
    assert estimate.complete_selection
    assert estimator.calculate(selection, ready) is estimate
    before_verification = EstimateSources(bookmarks=records)
    changed = estimator.calculate(selection, before_verification)
    assert (changed.known, changed.verified, changed.unknown, changed.new) == (6, 0, 6, 0)
    authors = EstimateSelection(authors=('11', '11'), target_type='illust')
    result = estimator.calculate(authors, ready)
    assert (result.authors, result.known) == (1, 5)
    assert not result.complete_selection
def test_new_pages_and_capacity_use_verified_local_image_sizes():
    saved, new = record(1), replace(record(2), page_count=3)
    catalog = ManagedReceiptSnapshot(
        (("receipt", {"work_id": "1", "author_id": "11", "page_count": 2, "illustration_type": 0,
                       "files": [{"bytes": 1048576}, {"bytes": 3145728}]}, "digest"),),
        {"1": (0, 1)}, {}, "catalog")
    result = DownloadEstimator().calculate(EstimateSelection(works=(saved, new)),
        EstimateSources(catalog=catalog, bookmarks=(saved, new), complete_artworks=True))
    assert (result.new, result.new_pages, result.estimated_bytes, result.pages_incomplete) == (1, 3, 6291456, False)
def test_unknown_pages_unfetched_ranges_and_no_sample_remain_unknown():
    unknown = replace(record(1), page_count_known=False)
    result = DownloadEstimator().calculate(EstimateSelection(works=(unknown,)),
        EstimateSources(bookmarks=(unknown,), complete_artworks=True))
    assert result.new_pages == 0 and result.pages_incomplete and result.estimated_bytes is None
    result = DownloadEstimator().calculate(EstimateSelection(authors=('11',)),
        EstimateSources(bookmarks=(record(2),), complete_artworks=True))
    assert result.new_pages == 2 and result.pages_incomplete and result.estimated_bytes is None
def test_animations_and_novels_never_supply_size_samples_or_image_pages():
    animation, novel, new = record(1, illustration_type=2), record(2, kind='novel'), record(3)
    catalog = ManagedReceiptSnapshot(
        (("receipt", {"work_id": "1", "author_id": "11", "page_count": 1, "illustration_type": 2,
                       "files": [{"bytes": 999999}]}, "digest"),),
        {"1": (0,)}, {}, "catalog")
    result = DownloadEstimator().calculate(EstimateSelection(works=(animation, novel, new)),
        EstimateSources(catalog=catalog, bookmarks=(animation, novel, new), complete_artworks=True))
    assert result.new_pages == 2 and result.pages_incomplete and result.estimated_bytes is None
def test_display_formats_capacity_and_incomplete_scope():
    from pixivvault_nicegui.download_estimate import DownloadEstimate
    from pixivvault_nicegui.ui.download_estimate import DownloadEstimatePanel

    class Label:
        def set_text(self, text): self.text = text
        def set_visibility(self, visible): self.visible = visible

    panel = SimpleNamespace(status=Label(), rows=[Label() for _ in range(5)])
    result = DownloadEstimate(0, 1, 0, 0, 1, True, 3, 1288490189, False)
    DownloadEstimatePanel._display(panel, result)
    assert panel.rows[3].text == '新規の目安 約 1 件・約 3 枚'
    assert panel.rows[4].text == '必要な容量の目安 約 1.2 GB'
    DownloadEstimatePanel._display(panel, replace(result, estimated_bytes=2 * 1024**2, pages_incomplete=True))
    assert panel.rows[4].text == '必要な容量の目安 約 2.0 MB（残りは実行時に確定）'

    saved = record(1)
    catalog = ManagedReceiptSnapshot((("receipt", {"work_id": "1", "author_id": "11", "page_count": 2, "illustration_type": 0, "files": [{"bytes": 1048576}, {"bytes": 1048576}]}, "digest"),), {"1": (0, 1)}, {}, "catalog")
    cases = ((EstimateSelection(authors=('11',)), True), (EstimateSelection(works=(replace(record(2), page_count_known=False),)), True), (EstimateSelection(works=(record(3),)), False), (EstimateSelection(works=(record(4, kind='novel'), record(5, illustration_type=2))), True))
    for selection, complete in cases:
        result = DownloadEstimator().calculate(selection, EstimateSources(catalog=catalog, bookmarks=(saved,), complete_artworks=complete))
        assert result.new_pages == 0 and result.pages_incomplete and result.estimated_bytes is None
        DownloadEstimatePanel._display(panel, result)
        assert '\u4e0d\u660e\uff08\u5b9f\u884c\u6642\u306b\u78ba\u5b9a\uff09' in panel.rows[3].text and '\u7d04 0 \u679a' not in panel.rows[3].text
        assert panel.rows[4].text == '\u5fc5\u8981\u306a\u5bb9\u91cf\u306e\u76ee\u5b89 \u4e0d\u660e\uff08\u5b9f\u884c\u6642\u306b\u78ba\u5b9a\uff09'
    result = DownloadEstimator().calculate(EstimateSelection(works=(saved,)), EstimateSources(catalog=catalog, complete_artworks=True))
    DownloadEstimatePanel._display(panel, result)
    assert not result.pages_incomplete and result.estimated_bytes == 0
    assert panel.rows[3].text == '\u65b0\u898f\u306e\u76ee\u5b89 \u7d04 0 \u4ef6\u30fb\u7d04 0 \u679a' and panel.rows[4].text == '\u5fc5\u8981\u306a\u5bb9\u91cf\u306e\u76ee\u5b89 \u7d04 0.0 MB'
