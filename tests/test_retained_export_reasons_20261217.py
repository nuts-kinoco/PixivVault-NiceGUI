from types import SimpleNamespace

from nicegui import Client, ui

from pixivvault_nicegui.save_exports import RetainedExport
from pixivvault_nicegui.ui.job_views import QueueView


def test_retained_rows_show_reason_without_failed_empty_notice():
    reason = '以前保存したファイルを保護するため、同一作品の更新を保留しています'
    offers = tuple(RetainedExport(f'job-{i}', 'bookmark-projection', f'target-{i}', f'作品{i}')
                   for i in range(4))
    jobs = SimpleNamespace(snapshot=lambda: (), faulted=False)
    exports = SimpleNamespace(status_messages=lambda: (), retained_requests=lambda: offers)
    services = SimpleNamespace(jobs=jobs, save_exports=exports, artworks=())
    counts = []
    client = Client(ui.page('/_retained_export_reasons'))
    view = None
    try:
        with client:
            view = QueueView(services, failed_only=True,
                             on_failed_count=lambda count, **kw: counts.append((count, kw)))
            rows = [item for item in view.retained_list.default_slot.children if isinstance(item, ui.row)]
            assert len(rows) == 4
            assert any('（4件）' in getattr(item, 'text', '') for item in view.retained_list.descendants())
            assert sum(getattr(item, 'text', '') == reason for item in view.retained_list.descendants()) == len(offers)
            for entry, row in zip(offers, rows):
                texts = [getattr(item, 'text', '') for item in row.descendants()]
                assert entry.title + ' · ' + entry.job_id in texts
                assert texts.count(reason) == 1
                assert '再試行' in texts
            assert not any('失敗したジョブはありません' in getattr(item, 'text', '')
                           for item in view.list.descendants())
            assert counts[-1] == (0, {'has_retained_exports': True})
    finally:
        if view is not None:
            view.close()
        client.delete()
