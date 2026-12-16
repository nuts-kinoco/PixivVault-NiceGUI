from z_learning_support_20261118 import open_discovery_view


async def test_recovery_controls_remain_outside_closed_settings(tmp_path, monkeypatch):
    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=1)
    try:
        assert not view.settings_panel.visible
        for control in (view.undo_button, view.retry_button, view.save_retry_button,
                        view.reload_button, view.fetch_button, view.refill_status, view.managed_button):
            assert view.settings_panel not in _ancestors(control)
    finally:
        await cleanup()


def _ancestors(element):
    while element.parent_slot is not None:
        element = element.parent_slot.parent
        yield element
