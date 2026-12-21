from threading import Event, Lock
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.ui.automation_dialog import summaries


@pytest.mark.parametrize('causes, expected', [
    (['gate_unverified'], '状態を確認できません'),
    (['gate_unverified', 'durable_gate'], '取得停止中'),
])
def test_automation_distinguishes_unknown_gate_from_confirmed_stop(monkeypatch, causes, expected):
    monkeypatch.setattr('pixivvault_nicegui.request_policy.metadata_auto_rate_stopped', lambda: False)
    schedule = SimpleNamespace(interval_hours=1, startup_check=False, next_due_utc=None, last_due_utc=None)
    runner = SimpleNamespace(display_state=(schedule, None), display_phase='idle', display_failure=None)
    policy = SimpleNamespace(_rate_stopped=False, progress_snapshot=lambda: [
        {'phase': 'stopped', 'stop_cause': cause, 'status': None} for cause in causes])
    services = SimpleNamespace(_request_retry=policy, managed_schedule_runner=runner,
        managed_scheduler=SimpleNamespace(), managed_downloads=object(), live_client=None,
        _metadata_auto_seen=True, _metadata_run_lock=Lock(), _metadata_cancel_event=Event())
    result = summaries(services)
    assert result['scheduler'].state == expected
    assert result['metadata'].state == expected
    assert result['scheduler'].stopped and result['metadata'].stopped
