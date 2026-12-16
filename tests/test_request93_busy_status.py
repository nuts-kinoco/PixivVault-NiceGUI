from pixivvault_nicegui.auth_status import status_from_result
from pixivvault_nicegui.native_auth_result import NativeAuthResult
from pixivvault_nicegui.ui.request_status_view import retry_status_text


def test_busy_confirmation_describes_previous_check_not_current_stop():
    result = NativeAuthResult('busy')
    status = status_from_result(result)
    assert '認証確認未完了' in status.text
    assert '通信停止中' not in status.text
    record = dict(phase='cancelled', attempt=1, limit=1, status=None, stop_cause='gate_busy')
    text = retry_status_text([record])
    assert '確認できませんでした' in text


def test_busy_notice_does_not_claim_stop_is_active():
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.request_status_view import RequestStatusView

    record = dict(phase='cancelled', attempt=1, limit=1, status=None,
                  stop_cause='gate_busy', notice_id='busy')
    class Policy:
        def progress_snapshot(self):
            return [record]
    client = Client(ui.page('/_request93_busy_notice'))
    try:
        with client:
            view = RequestStatusView(Policy())
            try:
                assert view.unrecheckable_status.visible
                assert '停止は維持中' not in view.unrecheckable_status.text
            finally:
                view.close()
    finally:
        client.delete()
