import pytest

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import VaultResponse
from pixivvault_nicegui.premium_read import unavailable_message
from test_premium_borrow_routes import transport


@pytest.mark.parametrize(('status', 'code'), [
    (400, 'viewer-read-bad-request'),
    (404, 'viewer-work-unavailable'),
])
def test_viewer_app_detail_reports_specific_http_failure(status, code):
    shaft = transport(lambda *args, **kwargs: VaultResponse(status, {}))
    with pytest.raises(VaultError) as error:
        shaft.illust_detail('synthetic-access', illust_id='101')
    assert error.value.code == code
    assert unavailable_message(code)

@pytest.mark.parametrize(('status', 'code'), [
    (400, 'viewer-read-bad-request'),
    (404, 'viewer-work-unavailable'),
])
def test_viewer_shows_specific_app_failure(status, code):
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
    from pixivvault_nicegui.viewer_metadata import ViewerRead
    from test_borrow_viewer_stage2 import FakeVault, WORK, AUTHOR

    shaft = transport(lambda *args, **kwargs: VaultResponse(status, {}))
    vault = FakeVault()
    vault.illust_detail = lambda work: shaft.illust_detail('synthetic-access', illust_id=work)
    with pytest.raises(BorrowedReadUnavailable) as error:
        ViewerRead(vault, object(), WORK, AUTHOR, restriction=1).details()
    assert error.value.code == code
    assert f'HTTP {status}' in error.value.message()
