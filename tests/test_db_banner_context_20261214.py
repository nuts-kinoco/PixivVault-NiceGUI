"""The storage label describes the launch context, never the request-stop state."""
from contextlib import contextmanager, nullcontext
import re
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, TransportFailed
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from pixivvault_nicegui.ui.shell import DemoShell
from pixivvault_nicegui.ui.theme import CSS


@contextmanager
def _shell(tmp_path, *, isolated, managed):
    if isolated:
        (tmp_path / '.pixivvault-isolated-test-workspace').write_bytes(
            b'PixivVault isolated source test workspace v1\n')
    with isolated_test_workspace(tmp_path) if isolated else nullcontext():
        services = ApplicationServices(120)
        client = Client(ui.page('/_db_banner_context'))
        try:
            # Identical display-only path in both modes; no real reader or storage.
            if managed:
                services.pixiv_download_root = tmp_path / 'downloads'
            services._request_retry = RequestRetryPolicy(
                lambda: SimpleNamespace(retry_limit=1, rate_limit_wait_seconds=3))
            with client:
                shell = DemoShell(services)
                try:
                    yield shell
                finally:
                    shell.close()
        finally:
            client.delete()
            services.close()


def _summary(banner):
    status, = (node for node in (banner, *banner.descendants())
               if node.props.get('role') == 'status')
    return status.text


@pytest.mark.asyncio
@pytest.mark.parametrize('managed', [False, True], ids=['no-storage', 'managed'])
@pytest.mark.parametrize('isolated', [False, True], ids=['ordinary', 'test-owner'])
async def test_launch_context_not_save_path_decides_the_visible_label(tmp_path, isolated, managed):
    with _shell(tmp_path, isolated=isolated, managed=managed) as shell:
        if managed and not isolated:
            assert not any(n.props.get('data-testid') == 'db-status-banner'
                           for n in shell.root.descendants())
            return
        banner = shell.db_banner
        text = _summary(banner)
        assert ('隔離試験' in text) is isolated
        assert '本番DB' not in text
        tone = 'pv-db-isolated' if isolated else 'pv-db-passive'
        assert set(banner.classes) & {'pv-db-production', 'pv-db-isolated', 'pv-db-passive'} == {tone}
        if managed:
            assert 'downloads' in text
        else:
            prefix = "隔離試験 · DB" if isolated else "DB"
            assert text == f"{prefix}: なし（まだ保存していません）"
        for node in (banner, *banner.descendants()):
            assert node.props.get('role') != 'alert'
            assert node.props.get('aria-live') != 'assertive'
            assert not {'pv-alert-banner', 'pv-warning-banner'}.intersection(node.classes)
            assert node.props.get('name') not in {'warning', 'error'}
        assert '⚠' not in text


def test_storage_tones_are_separate_from_the_error_palette():
    # Theme contract only; pixel appearance is verified separately in Native.
    for cls, background, foreground in (
        ('pv-db-production', 'container', 'on-surface'),
        ('pv-db-isolated', 'caution-fill', 'on-caution'),
        ('pv-alert-banner', 'error-bg', 'error-text'),
    ):
        rule, = re.findall(r'^\.' + cls + r'\s*\{([^{}]+)\}', CSS, re.MULTILINE)
        styles = dict(part.strip().split(':', 1) for part in rule.split(';') if part.strip())
        assert styles['background'].strip() == f'var(--pv-{background})'
        assert styles['color'].strip() == f'var(--pv-{foreground})'


@pytest.mark.asyncio
async def test_isolation_is_named_in_the_accessible_detail_and_full_path(tmp_path):
    with _shell(tmp_path, isolated=True, managed=True) as shell:
        entry, = (n for n in shell.db_banner.descendants()
                  if n.props.get('data-testid') == 'db-warning-details')
        dialog, = (n for n in shell.client.layout.descendants()
                   if n.props.get('data-testid') == 'db-warning-dialog')
        assert entry.props['aria-haspopup'] == 'dialog'
        assert dialog.props['data-pv-focus-origin'] == entry.html_id
        title, = (n for n in dialog.descendants() if n.html_id == dialog.props['aria-labelledby'])
        assert title.props['role'] == 'heading' and '隔離試験' in title.text
        assert any(getattr(n, 'text', '') == f'隔離試験: {tmp_path / "downloads"}'
                   for n in dialog.descendants())
        assert any(n.props.get('data-testid') == 'db-warning-close' and n.enabled
                   for n in dialog.descendants())


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [HTTPStatusRejected(503), TransportFailed()], ids=['503', 'transport'])
async def test_exhausted_request_does_not_announce_a_global_stop(tmp_path, error):
    with _shell(tmp_path, isolated=False, managed=True) as shell:
        view = shell.request_status_view
        policy = view.policy

        def reject():
            raise error

        with pytest.raises(type(error)):
            policy.execute(reject, deadline=policy.clock() + 30)
        view.refresh()
        shell.automation.open()
        assert not any(label.visible for label in shell.automation.recovery_reasons.values())
        assert view.label.visible and '試行 1/1で取得を終了' in view.label.text
        assert not view.stop_details.visible
        assert policy.execute(lambda: 'ok', deadline=policy.clock() + 30) == 'ok'


@pytest.mark.asyncio
@pytest.mark.parametrize('isolated', [False, True], ids=['ordinary', 'test-owner'])
async def test_managed_label_and_real_policy_stop_remain_distinct(tmp_path, isolated):
    with _shell(tmp_path, isolated=isolated, managed=True) as shell:
        banner = shell.db_banner if isolated else None
        before = _summary(banner) if banner else None
        if not isolated:
            assert not any(n.props.get('data-testid') == 'db-status-banner'
                           for n in shell.root.descendants())
        view = shell.request_status_view
        policy = view.policy
        calls = []

        def reject():
            calls.append(429)
            raise HTTPStatusRejected(429)

        view.refresh()
        assert not view.root.visible
        with pytest.raises(HTTPStatusRejected):
            policy.execute(reject, deadline=policy.clock() + 30)
        view.refresh()
        assert view.root.visible and view.label.visible
        assert view.label.props['data-rate-stop'] == 'true'
        assert 'pv-alert-banner' in view.label.classes
        assert view.label.text == 'アクセス制限。再起動後に手動再開'
        assert '取得停止中（HTTP 429・1/1）' in view.stop_reason.text
        assert '保存済み' in view.stop_reason.text and '閲覧できます' in view.stop_reason.text
        assert view.stop_details.visible and view.restart_guidance.visible
        assert '再起動' in view.restart_guidance.text and '手動' in view.restart_guidance.text
        shell.automation.open()
        assert any(label.visible and '保存済み' in label.text and '再起動' in label.text
                   for label in shell.automation.recovery_reasons.values())
        shell.automation.dialog.close()
        if isolated:
            assert banner.visible and _summary(banner) == before
        else:
            assert not any(n.props.get('data-testid') == 'db-status-banner'
                           for n in shell.root.descendants())
        with pytest.raises(HTTPStatusRejected) as stopped:
            policy.execute(reject, deadline=policy.clock() + 30)
        assert stopped.value.status_code == 429 and calls == [429]
