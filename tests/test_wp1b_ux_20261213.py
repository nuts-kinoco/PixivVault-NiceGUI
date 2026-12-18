from types import SimpleNamespace

from nicegui import Client, ui

from pixivvault_nicegui.ui.job_views import DownloadView, QueueView, LABELS


def test_queue_controls_and_download_button():
    client = Client(ui.page('/_wp1b_ux'))
    queue = download = None
    try:
        with client:
            services = SimpleNamespace(jobs=None, artworks=(), queue_log=None)
            queue = QueueView(services)
            download = DownloadView(services)
            assert LABELS['stopping'] == '停止処理中'
            assert 'pv-queue-state-chip' in queue.chips['all'].classes
            assert 'pv-btn-primary' in download.submit_button.classes
            assert queue.log_toggle.text == 'ログを隠す'
            queue.toggle_log()
            assert queue.log_toggle.text == 'ログを表示'
            queue.search('見つからない')
            assert any(getattr(node, 'text', '') == '検索結果 0件（全0件中）'
                       for node in queue.list.descendants())
            queue._clear_search()
            assert queue.query == ''
            assert not any(node.props.get('data-testid') == 'download-detail-selection'
                           for node in download.details.root.descendants())
    finally:
        if queue:
            queue.close()
        if download:
            download.close()
        client.delete()
