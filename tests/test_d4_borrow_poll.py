from types import SimpleNamespace

from pixivvault_nicegui.ui.shell import DemoShell


def test_borrow_poll_only_updates_switch_when_display_changes():
    class Switch:
        value = False
        enabled = True
        calls = []
        enable_calls = []

        def set_value(self, value):
            self.calls.append(value)
            self.value = value

        def set_enabled(self, value):
            self.enable_calls.append(value)
            self.enabled = value

    class Gate:
        state = {'enabled': False, 'pending': False}

        def status(self):
            return dict(self.state)

    gate = Gate()
    shell = DemoShell.__new__(DemoShell)
    shell.closed = False
    shell.borrow_switch = Switch()
    shell.services = SimpleNamespace(external_vault=object(), premium_authorization=gate)
    shell.borrow_dialog = None
    shell.personal_view = None
    shell.library = None
    shell._syncing_borrow = False

    shell.sync_borrow()
    shell.sync_borrow()
    assert shell.borrow_switch.calls == []
    assert shell.borrow_switch.enable_calls == []
    gate.state['pending'] = True
    shell.sync_borrow()
    shell.sync_borrow()
    assert shell.borrow_switch.calls == [True]
    gate.state.update(pending=False, enabled=False)
    shell.sync_borrow()
    assert shell.borrow_switch.calls == [True, False]
    gate.state['verifying'] = True
    shell.sync_borrow()
    shell.sync_borrow()
    assert shell.borrow_switch.enable_calls == [False]
    gate.state['verifying'] = False
    shell.sync_borrow()
    shell.sync_borrow()
    assert shell.borrow_switch.enable_calls == [False, True]
