"""Associate a shell-owned view's fallback cleanup with its current shell."""


def register_view_cleanup(client, close):
    client.on_delete(close)
    owned = getattr(client, 'pixivvault_view_delete_handlers', None)
    if owned is not None:
        owned.add(client.delete_handlers[-1])
