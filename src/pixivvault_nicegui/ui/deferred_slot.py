"""Keep closed controls out of the browser until their first use."""

from nicegui import ui


class DeferredSlot(ui.element, component='deferred_slot.js'):
    def mount(self):
        # Leave already-mounted controls in place when the parent is hidden.
        self.props['active'] = True

    def mount_when_expanded(self, expansion):
        def on_change(event):
            if event.value:
                self.mount()

        expansion.on_value_change(on_change)
        return self
