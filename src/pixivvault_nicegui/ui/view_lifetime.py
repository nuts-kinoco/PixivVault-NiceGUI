"""Associate a shell-owned view's fallback cleanup with its current shell."""


def save_generation_retired(services):
    # A busy old root stays open for already accepted jobs after a switch.
    return (getattr(services, 'closing', False) or getattr(services, 'closed', False)
            or getattr(services, '_save_drain_admission', None) is not None)


def register_view_cleanup(client, close):
    client.on_delete(close)
    owned = getattr(client, 'pixivvault_view_delete_handlers', None)
    if owned is not None:
        owned.add(client.delete_handlers[-1])


def activate_reused_detail_timer(root, timer, interval, callback):
    """Rearm a live pane without reactivating an irreversibly retired UI timer."""
    if root.is_deleted or root.client.is_deleted:
        return None
    if timer._is_canceled or timer.is_deleted or timer.callback is None:
        # NiceGUI may already have detached a timer after the loop's cleanup.
        # Dispose a still-mounted one before replacing it in the pane it serves.
        slot = timer.parent_slot
        if not timer.is_deleted and slot is not None and timer in slot.children:
            timer.delete()
        from nicegui import ui
        with root:
            timer = ui.timer(interval, callback, active=False, immediate=False)
    timer.activate()
    return timer
