import pytest

from test_premium_authorization import TEST_PASSWORD
from test_premium_popup_recovery import Harness


@pytest.mark.asyncio
async def test_popular_ordinary_results_without_premium_evidence_leave_borrow_off(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    harness.transport.probe_premium = None
    harness.transport.response = {'illusts': [{'id': 1, 'total_bookmarks': 1500}]}
    try:
        dialog = harness.open_dialog()
        await harness.submit(TEST_PASSWORD, 'synthetic-signing-key')
        assert harness.gate.status()['enabled'] is False
        assert harness.vault.status()['open'] is False
        assert not harness.keeper
        assert [call[0] for call in harness.transport.calls] == ['refresh']
        assert 'プレミアムを確認できませんでした' in dialog.notice.text
    finally:
        harness.close()
