"""Keep closed controls out of the browser until their first use."""

from nicegui import ui


class DeferredSlot(ui.element, component='deferred_slot.js'):
    def mount(self):
        # Leave already-mounted controls in place when the parent is hidden.
        self.props['active'] = True
