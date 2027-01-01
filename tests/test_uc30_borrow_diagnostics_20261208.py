import json
import logging

import pytest

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
from pixivvault_nicegui.viewer_metadata import ViewerRead
from test_borrow_viewer_stage2 import FakeVault, WORK, AUTHOR


@pytest.mark.parametrize('code', ['public-illust-unavailable', 'premium-read-rejected', 'invalid-response'])
def test_viewer_reports_sanitized_distinct_failure(code, caplog):
    vault = FakeVault()
    def fail(*args, **kwargs):
        raise VaultError(code)
    vault.public_illust = fail
    with caplog.at_level(logging.WARNING), pytest.raises(BorrowedReadUnavailable) as caught:
        ViewerRead(vault, object(), WORK, AUTHOR, restriction=0).details()
    assert caught.value.code == code
    assert code not in caught.value.message()
    assert '取得' in caught.value.message() or '確認' in caught.value.message()
    records = [json.loads(record.message) for record in caplog.records if record.name == 'pixivvault_nicegui.viewer_metadata']
    assert records == [{'event': 'borrowed_viewer_read_failed', 'reason': code, 'check': 'public-detail-envelope'}]
