import sys

from pixivvault_nicegui import crash_entry


def test_frozen_multiprocessing_child_is_answered_before_argument_parsing(monkeypatch):
    calls = []
    monkeypatch.setattr('multiprocessing.freeze_support', lambda: calls.append('freeze'))
    monkeypatch.setattr(sys, 'argv', ['app', '--internal-ugoira-codec'])
    # The malformed codec invocation returns before the bootstrap is imported,
    # so the order is observable without starting the application.
    assert crash_entry.main() == 1
    assert calls == ['freeze']
