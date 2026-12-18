from datetime import datetime

from pixivvault_nicegui.ui.view_history_view import ViewHistoryView


def test_history_timestamp_displays_local_time_and_missing():
    value = '2026-03-04T12:34:56+00:00'
    expected = datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    assert ViewHistoryView._facts({'open_count': 2, 'last_opened_at': value}) == f'開いた回数: 2　最終: {expected}'
    assert ViewHistoryView._facts({'open_count': 1, 'last_opened_at': None}).endswith('最終: —')
    assert ViewHistoryView._facts({'open_count': 1, 'last_opened_at': 'invalid'}).endswith('最終: —')
