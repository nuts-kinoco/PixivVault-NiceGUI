"""Fail closed when startup could not finish verifying saved media."""


def require_verified_startup(services):
    startup = getattr(services, 'media_startup', None)
    if startup is not None and getattr(startup, 'failed', False):
        raise RuntimeError('保存データを確認できませんでした。保存先を確認して再起動してください。')


class SavedMediaCheckpoint:
    """Also stop an already running export at its existing checkpoints."""

    def __init__(self, services, context):
        self._services = services
        self._context = context

    def checkpoint(self):
        require_verified_startup(self._services)
        return self._context.checkpoint()

    def __getattr__(self, name):
        return getattr(self._context, name)
