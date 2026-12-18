"""AR: foreground = reason and action; evidence and protections retained."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.duplicate_view import DuplicateView
from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog
from pixivvault_nicegui.ui.request_status_view import RequestStatusView
from pixivvault_nicegui.ui.shared_get_recovery_view import SharedGetRecoveryView
from pixivvault_nicegui.ui.stop_recovery_view import RATE_LIMIT_GUIDANCE, STEPS, StopRecoveryPanel


def _find(root, testid):
    return next(n for n in root.descendants() if n.props.get('data-testid') == testid)


@pytest.mark.asyncio
async def test_technical_details_do_not_hide_stop_or_required_confirmation(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    client = Client(ui.page('/_ar_recovery'))
    try:
        with client:
            panel = StopRecoveryPanel(NS())
            more = _find(panel.dialog, 'stop-recovery-details')
            assert not more.value and panel.check_button not in more.descendants()
            assert '通信なし' in panel.check_button.text
            texts = [getattr(n, 'text', '') for n in more.descendants()]
            assert all(step in texts for step in (*STEPS, RATE_LIMIT_GUIDANCE))

            pending = NS(deferred_status=None)
            view = SharedGetRecoveryView(NS(preview_uncertain_get_recovery=lambda: pending))
            await view.open()
            detail = _find(view.dialog, 'shared-get-recovery-constraints')
            assert not detail.value and detail.visible
            assert '不明' in view.instructions.text and '解除' in view.instructions.text
            assert '自動再送' in view.instructions.text and 'HTTP' not in view.instructions.text
            assert '401・403・429' in ''.join(getattr(n, 'text', '') for n in detail.descendants())
            assert view.acknowledge not in detail.descendants()
            assert view.acknowledge.visible and not view.confirm_button.enabled
            view.acknowledge.set_value(True)
            assert view.confirm_button.enabled
            view.cancel()
            assert not detail.visible and not view.confirm_button.enabled
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_duplicate_distinguishes_copy_and_move_before_execution(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    client = Client(ui.page('/_ar_duplicate'))
    try:
        with client:
            view = DuplicateView(NS())
            assert view.plan_button.text == '移動する対象を確認'
            assert view.undecidable_refresh.props['aria-label'] == '一覧を再読込'
            assert view.confirm_dialog is not None
            assert not view.relocation_choice.value
            view._sync_relocation_choice()
            assert 'コピー' in view.confirm_button.text
            view.relocation_choice.set_value(True)
            assert '移す' in view.confirm_button.text and 'コピー' not in view.confirm_button.text
            view.close()
    finally:
        client.delete()



@pytest.mark.asyncio
@pytest.mark.parametrize('source_kind', ['managed', 'legacy'])
async def test_duplicate_confirmation_text_tracks_selected_operation(monkeypatch, source_kind):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    item = NS(key='1:0', source=source_kind)
    plan = NS(items=(item,), groups=(), remaining=('g',), bytes_count=12,
              backup_bytes=24, mutation_allowed=True)
    client = Client(ui.page(f'/_ar_confirm_{source_kind}'))
    try:
        with client:
            view = DuplicateView(NS(plan=lambda *_: plan))
            view.active = True
            view.mode = 'near'
            view.scan_result = NS(groups=())
            view.selections = {'g': {item.key}}
            await view.confirm()
            assert view.confirm_dialog.value and view.confirm_button.enabled
            if source_kind == 'legacy':
                assert not view.relocation_choice.enabled and view.relocation_choice.value is True
                assert '元ZIPから対象画像を除いて更新' in view.confirm_method.text
                assert '操作前のデータは退避先に保持' in view.confirm_method.text
                return
            assert view.relocation_choice.enabled and view.relocation_choice.value is False
            assert '元の画像はそのまま残ります' in view.confirm_method.text
            assert 'コピー' in view.confirm_button.text

            view.relocation_choice.set_value(True)
            assert '元の場所には残りません' in view.confirm_method.text
            assert '元の画像はそのまま残ります' not in view.confirm_method.text
            assert '移す' in view.confirm_button.text and 'コピー' not in view.confirm_button.text

            view.relocation_choice.set_value(False)
            assert '元の画像はそのまま残ります' in view.confirm_method.text
            assert 'コピー' in view.confirm_button.text

            view.relocation_choice.set_value(True)
            view.cancel_confirmation()
            assert not view.confirm_dialog.value and not view.confirm_button.enabled
            await view.confirm()
            assert view.relocation_choice.value is False
            assert '元の画像はそのまま残ります' in view.confirm_method.text
            assert 'コピー' in view.confirm_button.text
    finally:
        client.delete()

def test_optional_key_note_is_not_shown_for_required_setup():
    client = Client(ui.page('/_ar_premium'))
    try:
        with client:
            view = PremiumGateDialog(NS(status=lambda: {}))
            assert '空欄' in _find(view.password_dialog, 'premium-optional-hint').text
            view._reset_secret(setup=True)
            assert not any(n.props.get('data-testid') == 'premium-optional-hint'
                           for n in view.password_dialog.descendants())
            assert '両方が必要' in view.setup_note.text
            view.close()
    finally:
        client.delete()


@pytest.mark.parametrize(('cause', 'code', 'reason', 'step'), [
    ('durable_gate', 401, 'ログイン', '確認'),
    ('durable_gate', 403, '拒否', '全取得'),
    ('durable_gate', 429, '以前', '解除されません'),
    ('own_limit', 429, 'アクセス制限', '再起動'),
    ('shared_limit', 429, 'アクセス制限', '再起動'),
    ('gate_busy', None, '使用中', '待'),
    ('gate_unverified', None, '不明', '確認'),
])
def test_pinned_and_current_stops_are_not_confused(cause, code, reason, step):
    record = dict(phase='stopped', attempt=2, limit=3, status=code, notice_id=1,
                  stop_cause=cause, gate_problem='uncertain', gate_owners=('shared',))
    client = Client(ui.page(f'/_ar_notice_{cause}_{code}'))
    try:
        with client:
            view = RequestStatusView(NS(progress_snapshot=lambda: [record]), compact=True)
            assert reason in view.label.text and step in view.label.text
            assert 'HTTP' not in view.label.text and '共有側' not in view.label.text
            assert view.stop_details.visible and '共有側' in view.stop_reason.text
            if code:
                assert f'HTTP {code}' in view.stop_reason.text
            assert view.restart_guidance.visible is (cause in ('own_limit', 'shared_limit'))
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_recovery_refusal_keeps_technical_evidence_separate_from_next_step(monkeypatch):
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped

    def stopped():
        raise ManagedNetworkStopped(429)

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    client = Client(ui.page('/_ar_refusal'))
    try:
        with client:
            view = SharedGetRecoveryView(NS(preview_uncertain_get_recovery=stopped))
            await view.open()
            headline = _find(view.dialog, 'shared-get-recovery-action')
            details = _find(view.dialog, 'shared-get-recovery-failure-details')
            assert not details.value and details.visible and headline.visible
            assert '再起動' in headline.text and '解除されません' in headline.text
            assert 'HTTP' not in headline.text and 'STOP' not in headline.text
            assert view.notice in details.descendants()
            assert 'HTTP 429' in view.notice.text and '再起動しても残ります' in view.notice.text
            assert not view.confirm_button.visible and not view.confirm_button.enabled
            details.open()
            view.cancel()
            view.scope = NS(preview_uncertain_get_recovery=lambda: None)
            await view.open()
            assert not details.visible and not headline.visible
            assert '不要' in view.notice.text and view.notice not in details.descendants()
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_trash_warning_separates_file_health_and_delete_count(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    client = Client(ui.page('/_ar_trash'))
    try:
        with client:
            view = DuplicateView(NS())
            assert view.trash_dialog is not None
            view._trash_state = 'ready'
            view._trash_snapshot = NS(state='ready', purgeable_count=3, purgeable_bytes=300,
                                      copy_count=1, copy_bytes=100, excluded_pages=4,
                                      missing_count=1, corrupt_count=2, unconfirmed_count=0)
            view._trash_moves = (('b' * 32, 'ready', 2, 7), ('c' * 32, 'ready', 2, 8))
            view._render_trash()
            assert 'ごみ箱 3件' in view.trash_title.text
            assert '戻せません' in view.trash_warning.text
            assert view.trash_copy_count.text == 'ごみ箱の正常なファイル: 1件'
            assert 'ファイルが見つからない項目: 1件' in view.trash_status.text
            assert '破損・内容不一致の項目: 2件' in view.trash_status.text
            assert 'すべて削除' in view.trash_status.text
            details = _find(view.trash_dialog, 'duplicate-restore-details')
            assert not details.value and '2ページ' in details.text
            assert any('bbbbbbbb' in getattr(n, 'text', '') for n in details.descendants())
            assert view._trash_restore_buttons[0] not in details.descendants()
            assert len({b.props['aria-label'] for b in view._trash_restore_buttons}) == 2
            view.trash_confirm_count.set_value('1')
            assert not view._trash_count_confirmed()
            view.trash_confirm_count.set_value('3')
            assert view._trash_count_confirmed()
            view.close()
    finally:
        client.delete()
