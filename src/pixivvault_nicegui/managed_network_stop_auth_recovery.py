"""Explicit Native confirmation of a selected credential under a durable stop."""

from contextlib import ExitStack, contextmanager
import os
from urllib.error import HTTPError

from .managed_network_stop_gate import (
    ManagedNetworkGateStorageError, _http_gate_rejection,
    _report_stop_authority, _attach_gate_cleanup, _account_tag, _stop_account,
)
from .frozen_source_pin import FrozenSourceError, _open_held
from .managed_network_stop_profile_scope import _require_native_stop_owner
from .native_profile import NativeProfileError, _assert_chain
from .managed_network_stop_startup import selected_history_guard
from .pixiv_read_client import (
    API_ORIGIN, ClientClosed, CookieSourceRejected, HTTPStatusRejected, PixivReadError,
)
from .request_policy import request_scope
from .retry_after import retry_owner
from . import home_verification


class RecoveryAccountMismatch(Exception):
    """The selected account cannot clear this denial."""


@contextmanager
def _pin_cookie(path):
    try:
        _assert_chain(path, kind='file')
        descriptor = _open_held(path)
    except (FrozenSourceError, NativeProfileError, OSError):
        raise CookieSourceRejected() from None
    try:
        pinned = os.fstat(descriptor)

        def check():
            try:
                _assert_chain(path, kind='file')
                current = path.stat()
                keys = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns')
                if any(getattr(current, key) != getattr(pinned, key) for key in keys):
                    raise CookieSourceRejected()
            except (NativeProfileError, OSError):
                raise CookieSourceRejected() from None

        check()
        yield check
    finally:
        os.close(descriptor)


def recover_draft_auth(scope, shared_owner, cookie_file, save, checkpoint, commit_started, *,
                       on_denial=None):
    """Return the verified ID, or None when ordinary authentication applies."""
    from .managed_network_stop_reader import create_exact_managed_read_client

    local, shared = scope.gate, shared_owner.gate
    _require_native_stop_owner(scope.root, scope.profile_identity)
    shared_owner._check_owner()
    with (selected_history_guard(shared_owner, transfer_stop=False, auth_profile=scope) as histories,
          local._exclusive(),
          shared._exclusive(), retry_owner(shared), ExitStack() as pins):
        checkpoint()
        _require_native_stop_owner(scope.root, scope.profile_identity)
        shared_owner._check_owner()
        local_state, shared_state = local._snapshot_locked(), shared._snapshot_locked()
        # Manual confirmation may cross a STOP, never a server wait. Check
        # before archiving the previous evidence or changing either owner.
        for gate in (local, shared):
            gate._require_retry_elapsed()
        for _, _, record in histories:
            shared_state = shared._trip_locked(record['status'])
        if not local_state.blocked and not shared_state.blocked:
            with _report_stop_authority('shared'):
                shared._no_inflight()
            return None

        with _report_stop_authority('shared'):
            previous = shared_owner._inspect_inflight_locked(shared_state, for_auth=True)
        denial = any(state.status_code in (403, 429) for state in (local_state, shared_state))
        if not denial:
            # Preserve the existing 401 fence even for a malformed draft.
            if not local_state.blocked:
                local_state = local._trip_locked(401)
            if not shared_state.blocked:
                shared_state = shared._trip_locked(401)
        check_cookie = pins.enter_context(_pin_cookie(cookie_file))
        urls = iter((API_ORIGIN + '/', API_ORIGIN + '/ajax/user/extra'))
        with create_exact_managed_read_client(cookie_file, local) as reader:
            if not any(cookie.name == 'PHPSESSID' for cookie in reader._cookies):
                raise CookieSourceRejected()
            # Only the stop records name the stopped account. A record
            # without one (older format) clears on any successful check.
            expected = {state.account_tag for state in (local_state, shared_state)} - {None}
            if denial and on_denial is not None:
                on_denial()
            if (expected and reader._cookie_user_id is not None
                    and _account_tag(reader._cookie_user_id) not in expected):
                raise RecoveryAccountMismatch()

            # Fence both owners before the first GET. A copied STOP belongs
            # to the original request, never to the draft being tried.
            if not shared_state.blocked:
                with _stop_account(local_state.account_tag):
                    shared_state = shared._trip_locked(local_state.status_code)
            if not local_state.blocked:
                with _stop_account(shared_state.account_tag):
                    local_state = local._trip_locked(shared_state.status_code)
            raw_transport = reader._transport.transport
            if previous is not None:
                # Make room for a new intent without losing the old response.
                # Both gates remain blocked until verification and save succeed.
                with _report_stop_authority('shared'):
                    if shared_owner._inspect_inflight_locked(shared_state, for_auth=True) != previous:
                        raise ManagedNetworkGateStorageError('shared STOP response changed')
                    shared_owner._archive_get_locked()

            def confirm(request, timeout, limit, deadline):
                if (request.get_method() != 'GET' or request.data is not None
                        or request.full_url != next(urls, None)):
                    raise ManagedNetworkGateStorageError('unexpected authentication request')
                checkpoint()
                check_cookie()
                with _report_stop_authority('shared'), shared._inflight(confirming=True) as intent:
                    try:
                        checkpoint()
                    except ClientClosed:
                        shared._finish_inflight(intent)
                        raise
                    try:
                        try:
                            response = raw_transport(request, timeout, limit, deadline)
                        except HTTPError as error:
                            raise _http_gate_rejection(error) from None
                    except HTTPStatusRejected as error:
                        status = error.status_code
                        if status in (403, 429):
                            shared._record_observed_stop(intent, error)
                            try:
                                shared._advance_stop_locked(status)
                            except ManagedNetworkGateStorageError as failure:
                                try:
                                    with _report_stop_authority('local'):
                                        local._advance_stop_locked(status)
                                except ManagedNetworkGateStorageError as local_error:
                                    _attach_gate_cleanup(failure, local_error)
                                raise
                            local._advance_stop_locked(status)
                        else:
                            uncertain = shared._settle_failed_get(intent, error)
                            if uncertain is not None and status != 401:
                                raise uncertain from None
                        raise
                    except PixivReadError as error:
                        uncertain = shared._settle_failed_get(intent, error)
                        if uncertain is not None:
                            raise uncertain from None
                        raise
                    else:
                        shared._finish_inflight(intent)
                        return response

            reader._transport = confirm
            with request_scope(checkpoint=checkpoint, allow_retry=False):
                uid = home_verification.verify_draft(reader)
            if expected and _account_tag(uid) not in expected:
                raise RecoveryAccountMismatch()

        if reader.shutdown_unverified:
            raise ManagedNetworkGateStorageError('authentication HTTPS cleanup unverified', authority='shared')
        check_cookie()
        _require_native_stop_owner(scope.root, scope.profile_identity)
        shared_owner._check_owner()
        shared._no_inflight()
        commit_started.set()
        checkpoint()
        with save(uid, local_state.revision + 1, shared_state.revision + 1):
            check_cookie()
            _require_native_stop_owner(scope.root, scope.profile_identity)
            shared_owner._check_owner()
            shared._no_inflight()
            if histories:
                from .managed_stop_legacy import recheck_histories, record_resolution
                recheck_histories(shared_owner, histories)
                # Publish while both fences are still closed. A receipt only
                # takes effect once the matching clear revision is durable.
                record_resolution(shared_owner, histories, shared_state.revision + 1)
            local._advance_stop_locked(None)
            shared._advance_stop_locked(None)
        return uid
