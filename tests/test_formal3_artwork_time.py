from datetime import datetime

from nicegui import Client, ui

from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer


def test_viewer_detail_displays_posted_time_locally():
    client = Client(ui.page('/formal3-artwork-time'))
    try:
        with client:
            viewer = ArtworkViewer(*(lambda: None for _ in range(5)))
        value = '2026-03-04T12:34:56+00:00'
        expected = datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M')
        viewer.set_detail_values('', (), date=value)
        assert f'投稿日 {expected} ·' in viewer.numbers.text
        viewer.set_detail_values('', (), date='2026-03-04')
        assert '投稿日 2026-03-04 ·' in viewer.numbers.text
        viewer.set_detail_values('', (), date='bad')
        assert '投稿日 不明 ·' in viewer.numbers.text
    finally:
        client.delete()
