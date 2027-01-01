"""Adopt a confirmed same-account extension receipt in the active Native reader."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import os

from .extension_cookie_store import COOKIE_LIMIT, CookieCommit, _identity, _read_stable
from .pixiv_read_client import CookieSourceRejected
from . import home_verification


class ExtensionCookieAdoption:
    """One ordinary, already-authorized check per changed committed receipt.

    This path does not clear STOP, change account, rebuild a profile, or
    retransmit a previously refused attempt.
    """

    def __init__(self, services, profile):
        self.services = services
        self.profile = profile
        self._pending = None
        self._highest = -1
        self._task = None

    def submit(self, receipt):
        if (home_verification.pending() or type(receipt) is not CookieCommit or not receipt.changed or
                self.services.closing or self.profile._closed):
            return
        loop = self.profile._loop
        if loop is None or loop.is_closed():
            return

        def enqueue():
            if (home_verification.pending() or self.services.closing or self.profile._closed or
                    receipt.profile_revision <= self._highest):
                return
            self._highest = receipt.profile_revision
            self._pending = receipt
            if self._task is None or self._task.done():
                self._task = self.profile._spawn(self._run())

        loop.call_soon_threadsafe(enqueue)

    async def _run(self):
        while self._pending is not None and not self.services.closing:
            receipt, self._pending = self._pending, None
            try:
                await self._show_pending(receipt)
                await self._adopt(receipt)
            except Exception:
                # Unknown ownership, storage or STOP states are a refusal.
                # Never log file, identity, receipt, response or raw exception.
                continue

    async def _show_pending(self, receipt):
        mark = getattr(self.profile, '_mark_extension_cookie_saved_pending', None)
        if not callable(mark):
            return

        def saved_is_current():
            with self.profile.store.pinned_snapshot(include_adoptions=True) as (chosen, adoptions, _):
                return (chosen.revision == receipt.profile_revision
                        and chosen.cookie_file == receipt.cookie_file
                        and self._has_receipt(adoptions, receipt))

        # A locally exact receipt may be pending even when the existing
        # account proof or network gate refuses adoption. This checks no credentials.
        if (await asyncio.to_thread(saved_is_current) and not self.services.closing
                and not self.profile._closed):
            mark()

    def _active_context(self):
        profile = self.profile
        local = profile.managed_network_stop_scope
        shared = profile.shared_network_stop_scope
        reader = self.services.live_client
        coordinator = profile._cookie_expiry_coordinator
        if (self.services.closing or profile._closed or profile._applying_profile
                or profile._recovery_restart_required or getattr(profile, 'automatic_requests_deferred', False)
                or not profile.auth_stop_required or not profile.auth_shared_stop_required
                or local is None or shared is None or reader is None or coordinator is None
                or coordinator._profile is not profile.store
                or getattr(reader, '_expiry_coordinator', None) is not coordinator):
            raise CookieSourceRejected()
        return reader, coordinator, local, shared

    def _same_active(self, context):
        return all(current is previous for current, previous in zip(self._active_context(), context))

    def _expected(self, receipt, context):
        reader, coordinator, _, _ = context
        old = coordinator._snapshot
        if (coordinator._closed or reader._closed or reader not in coordinator._readers
                or old.cookie_file is None or old.cookie_file == receipt.cookie_file
                or receipt.profile_revision <= old.revision):
            raise CookieSourceRejected()
        identity, epoch = reader._identity_snapshot()
        if identity is None or identity != coordinator._identity:
            raise CookieSourceRejected()
        _, _, local, shared = context
        for item in coordinator._readers:
            if not item._closed:
                transport = item._transport
                if (getattr(transport, 'gate', None) is not local.gate
                        or getattr(transport, 'shared_gate', None) is not shared.gate):
                    raise CookieSourceRejected()
        return replace(old, cookie_file=receipt.cookie_file,
                       revision=receipt.profile_revision), identity, epoch

    def _rate_open(self):
        home_verification.require_open()
        self.profile.auth_retry_policy.require_rate_open()
        policy = self.services._request_retry
        if policy is not None:
            policy.require_rate_open()

    @contextmanager
    def _admission(self, context):
        from .managed_network_stop_profile_scope import _require_native_stop_owner
        from .managed_network_stop_startup import selected_history_guard
        from .gate_refusal_state import gate_observation

        _, _, local, shared = context
        self._rate_open()
        # Match the established local->shared lock order; _permission is only
        # observation/admission, not a send and not an in-flight reservation.
        with (gate_observation(), selected_history_guard(shared, transfer_stop=False),
              local.gate._permission(), shared.gate._permission()):
            _require_native_stop_owner(local.root, local.profile_identity)
            shared._check_owner()
            self._rate_open()
            yield local.gate._snapshot_locked().revision, shared.gate._snapshot_locked().revision

    @staticmethod
    @contextmanager
    def _pin_receipt(receipt):
        from .frozen_source_pin import _open_held

        if os.name != 'nt' or not receipt.metadata_sha256:
            raise CookieSourceRejected()
        paths = ((receipt.cookie_file, receipt.sha256, COOKIE_LIMIT),
                 (receipt.cookie_file.parent / 'generation.json', receipt.metadata_sha256, 2048))
        with ExitStack() as held:
            opened = []
            for path, digest, maximum in paths:
                descriptor = _open_held(path)
                held.callback(os.close, descriptor)
                opened.append((path, digest, maximum, _identity(os.fstat(descriptor))))

            def check():
                for path, digest, maximum, file_id in opened:
                    _, proof = _read_stable(path, maximum)
                    if proof.sha256 != digest or proof.identity != file_id:
                        raise CookieSourceRejected()

            check()
            yield check

    @staticmethod
    def _has_receipt(adoptions, receipt):
        revision = receipt.profile_revision
        return (str(receipt.cookie_file), receipt.sha256, receipt.metadata_sha256,
                revision, revision) in adoptions

    def _capture(self, receipt, context):
        _, coordinator, _, _ = context
        if not coordinator.lock.acquire(blocking=False):
            raise CookieSourceRejected()
        try:
            expected, identity, epoch = self._expected(receipt, context)
            with (self._admission(context) as revisions,
                  self.profile.store.pinned_snapshot(include_adoptions=True) as (selected, adoptions, _)):
                if selected != expected or not self._has_receipt(adoptions, receipt):
                    raise CookieSourceRejected()
            return expected, identity, epoch, revisions
        finally:
            coordinator.lock.release()

    def _install(self, receipt, context, capture, recheck):
        reader, coordinator, _, _ = context
        expected, identity, epoch, revisions = capture
        if not coordinator.lock.acquire(blocking=False):
            return None
        try:
            if not self._same_active(context) or self._expected(receipt, context) != (expected, identity, epoch):
                return None
            with (self._admission(context) as observed,
                  self.profile.store.pinned_snapshot(include_adoptions=True) as (selected, adoptions, _)):
                if observed != revisions or selected != expected or not self._has_receipt(adoptions, receipt):
                    return None
                recheck()
                with coordinator.prepare_verified_recovery(selected, identity, *observed) as install:
                    if install is None or not self._same_active(context):
                        return None
                    recheck()
                    install()  # only readers; never mutate a gate or profile here
                    installed_identity, installed_epoch = reader._identity_snapshot()
                    if installed_identity != identity or installed_epoch == epoch:
                        return None
                    return installed_identity, installed_epoch
        finally:
            coordinator.lock.release()

    def _publish_installed(self, context, expected, installed, result, proof):
        reader, coordinator, local, shared = context

        def current():
            return (self._same_active(context) and not coordinator._closed
                    and coordinator._snapshot == expected
                    and reader._identity_snapshot() == installed
                    and self.profile.store.snapshot() == expected
                    and not any(getattr(gate, '_observed_stop_status', None) is not None
                                for gate in (local.gate, shared.gate)))

        # A peer can revoke and even re-prove the same account while pins
        # close. Only the exact installed epoch can publish this success.
        # Match coordinator/reader lock order, without blocking for either.
        with ExitStack() as locks:
            for lock in (coordinator.lock, reader._identity_lock):
                if not lock.acquire(blocking=False):
                    return False
                locks.callback(lock.release)
            if not current():
                return False
            self._rate_open()
            profile = self.profile
            mark = getattr(profile, '_mark_verified_active_cookie_snapshot', None)
            restore_pending = getattr(profile, '_mark_extension_cookie_saved_pending', None)
            was_pending = getattr(profile, '_header_cookie_saved_not_applied', False)
            launch = profile.launch_snapshot
            published_revision = profile._auth_profile_revision
            published = False
            try:
                if callable(mark) and mark(expected) is False:
                    return False
                if not current():
                    return False
                self._rate_open()
                profile._auth_profile_revision = expected.revision
                profile._publish_auth(result, True, identity=proof)
                published = True
                return True
            finally:
                # The presentation hook can clear pending before a late
                # selection/rate refusal. Undo only our clear, not a newer
                # receipt's pending bit or a genuinely superseding adoption.
                if (not published and was_pending and callable(mark) and callable(restore_pending)
                        and not profile._header_cookie_saved_not_applied
                        and profile.launch_snapshot is launch
                        and profile._cookie_expiry_coordinator is coordinator
                        and self.services.live_client is reader
                        and coordinator._snapshot == expected
                        and profile._auth_profile_revision == published_revision):
                    restore_pending()

    @staticmethod
    async def _settled_worker(fn, *args):
        # A cancelled async waiter cannot release the Windows pins while a
        # worker is still opening them or using them at the install boundary.
        worker = asyncio.create_task(asyncio.to_thread(fn, *args))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await asyncio.gather(worker, return_exceptions=True)
            raise

    async def _adopt(self, receipt):
        context = self._active_context()
        capture = await asyncio.to_thread(self._capture, receipt, context)
        expected, identity, _, _ = capture
        pins = ExitStack()
        try:
            recheck = await self._settled_worker(pins.enter_context, self._pin_receipt(receipt))
            def current_receipt():
                if (not self._same_active(context)
                        or context[0]._identity_snapshot() != (identity, capture[2])
                        or self.profile.store.snapshot() != expected):
                    raise CookieSourceRejected()

            # Compose the existing draft's guards, not the manual 401 path.
            # A newer generation or changed owner cannot start a second GET.
            from .request_policy import request_scope
            with request_scope(checkpoint=current_receipt, before_send=current_receipt, allow_retry=False):
                current_receipt()
                result, proof = await self.profile._check_authentication_with_identity(
                    receipt.cookie_file, publish=False)
            if (result.code != 'verified' or proof is None or proof[0] != identity
                    or not self._same_active(context)):
                return False
            installed = await self._settled_worker(self._install, receipt, context, capture, recheck)
            if installed is None:
                return False
        finally:
            await asyncio.to_thread(pins.close)
        return self._publish_installed(context, expected, installed, result, proof)
