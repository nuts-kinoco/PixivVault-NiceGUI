"""Keep an explicit Pixiv operation bound to its originating screen and account."""
from ..pixiv_actions import ActionCancelled


def pixiv_action_services(services):
    """Resolve view-specific media proxies to their shared application owner."""
    while (parent := getattr(services, '_pixiv_action_services', None)) is not None:
        services = parent
    return services


class PixivActionRequest:
    def __init__(self, services, is_current):
        self.services = pixiv_action_services(services)
        self._is_current = is_current
        self._revision = getattr(self.services, 'pixiv_actions_revision', None)
        self.actions = getattr(self.services, 'pixiv_actions', None)
        self.account = self.actions.cached_verified_account_id if self.actions is not None else None
        self._reader = getattr(self.services, 'live_client', None)

    def cancelled(self):
        return (not self._is_current()
                or getattr(self.services, 'closing', False)
                or getattr(self.services, 'pixiv_actions', None) is not self.actions
                or getattr(self.services, 'pixiv_actions_revision', None) != self._revision
                or getattr(self.services, 'live_client', None) is not self._reader
                or (self.account is not None
                    and self.actions.cached_verified_account_id != self.account))

    async def verify_account(self):
        if self.cancelled():
            raise ActionCancelled()
        if self.account is None:
            self.account = await self.actions.verify_account(cancelled=self.cancelled)
        if self.cancelled():
            raise ActionCancelled()
        return self.account

    async def submit(self, intent, *, author_name, reconcile=False):
        if self.cancelled() or self.account is None or intent.account_id != self.account:
            raise ActionCancelled()
        send = self.actions.reconcile if reconcile else self.actions.execute
        # PixivActions also calls this guard at the final pre-POST checkpoint.
        return await send(intent, author_name=author_name, cancelled=self.cancelled)
