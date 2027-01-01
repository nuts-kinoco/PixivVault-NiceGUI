"""Tray close/restore commands for the single owned native window.

NiceGUI 3.18 forwards callable startup hooks through its spawn boundary. The
hook adds fixed methods to this application's Window instance, never a class or
framework source. The parent uses the existing native command queue without a
response waiter. A dedicated pipe reports the outcome without sharing NiceGUI responses.
"""
from __future__ import annotations

import hmac
import re
from threading import Event, Lock, RLock, Thread, Timer

from .external_vault import VAULT_SHUTDOWN_TIMEOUT
from .native_get_drain import NETWORK_DRAIN_TIMEOUT

_METHOD = "_pixivvault_request_tray_exit"
_RESTORE_METHOD = "_pixivvault_request_tray_restore"
_VAULT_CLOSE_READY = "_pixivvault_vault_close_ready"
_NETWORK_CLOSE_READY = "_pixivvault_network_close_ready"
_WINDOW_DISPATCH_TIMEOUT = 3.0
_OWNED_CHILD_EXIT_GRACE = 1.0


def _confirm_exit(window, *, active):
    """Display the original yes/no prompt on the owned form's UI thread."""
    from System import Action
    from System.Windows.Forms import MessageBox, MessageBoxButtons, MessageBoxIcon, DialogResult
    message = ('ダウンロードが実行中です。アプリを終了しますか？' if active is True
               else 'アプリを終了します。よろしいですか？' if active is False
               else '処理中または状態を確認できません。終了しますか？')
    result = []
    def show():
        result.append(MessageBox.Show(window.native, message, '終了確認',
                                      MessageBoxButtons.YesNo, MessageBoxIcon.Question))
    window.native.Invoke(Action(show))
    return bool(result and result[0] == DialogResult.Yes)


def _owned_spawn_identity():
    import multiprocessing
    import os

    parent = multiprocessing.parent_process()
    process = multiprocessing.current_process()
    if parent is None or process.name == 'MainProcess' or process.pid != os.getpid():
        return None
    return (process.pid, parent.pid)


def _exit_owned_native_child():
    """Exit only this spawned child; never address another process by PID."""
    import os

    if _owned_spawn_identity() is not None:
        os._exit(0)


def _owned_child_exit_watchdog(closed_event):
    """One self-exit timer, armed after closure or approved fallback only."""
    owned_identity = _owned_spawn_identity()
    armed = False
    lock = Lock()

    def expire():
        if _owned_spawn_identity() == owned_identity:
            _exit_owned_native_child()

    def arm():
        nonlocal armed
        if owned_identity is None:
            return
        with lock:
            if armed:
                return
            armed = True
            # A healthy child exits normally before this daemon can run.
            timer = Timer(_OWNED_CHILD_EXIT_GRACE, expire)
            timer.daemon = True
            timer.start()

    if owned_identity is not None:
        def wait_for_closed():
            # Watching the exact owned event avoids handler-order races on
            # pywebview's callback thread, and also accepts threading.Event.
            closed_event.wait()
            if closed_event.is_set():
                arm()
        Thread(target=wait_for_closed, daemon=True).start()
    return arm


def _valid_token(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def configure_owned_tray_exit(native_config, token, sender=None):
    """Reserve only an unused startup hook; leave foreign configuration intact."""
    if not _valid_token(token):
        return False
    start_args = getattr(native_config, "start_args", None)
    if not isinstance(start_args, dict):
        return False
    if (start_args.get("func") is install_owned_tray_exit
            and start_args.get("args") == (token, sender)):
        return True
    if "func" in start_args or "args" in start_args:
        return False
    start_args.update(func=install_owned_tray_exit, args=(token, sender))
    return True


def release_owned_tray_exit(native_config, token, sender=None):
    start_args = getattr(native_config, "start_args", None)
    if (isinstance(start_args, dict)
            and start_args.get("func") is install_owned_tray_exit
            and start_args.get("args") == (token, sender)):
        start_args.pop("func")
        start_args.pop("args")


def install_owned_tray_exit(token, sender=None):
    """Run in the native child; attach only to its unique master Window."""
    if not _valid_token(token):
        return None
    import webview

    windows = tuple(webview.windows)
    if len(windows) != 1:
        return None
    window = windows[0]
    if (getattr(window, "uid", None) != "master"
            or any(hasattr(window, name) for name in (_METHOD, _RESTORE_METHOD, _VAULT_CLOSE_READY, _NETWORK_CLOSE_READY))):
        return None
    gate = Lock()
    send_lock = RLock()
    allow_close = [False]
    vault_close_ready = Event()
    network_result_event = Event()
    network_result_lock = Lock()
    network_result = [None, None]
    next_serial = 0
    next_window_serial = 0
    generation = 0
    dispatch_lock = Lock()
    window_offer = None
    arm_owned_child_exit = _owned_child_exit_watchdog(window.events.closed)

    def _network_ready(supplied_token, serial, ready):
        if (not _valid_token(supplied_token) or not hmac.compare_digest(supplied_token, token)
                or type(serial) is not int or type(ready) is not bool):
            return None
        with network_result_lock:
            if network_result[0] == serial and network_result[1] is None:
                network_result[1] = ready
                network_result_event.set()
        return None

    def _vault_ready(supplied_token):
        if _valid_token(supplied_token) and hmac.compare_digest(supplied_token, token):
            vault_close_ready.set()

    def send(result):
        if sender is not None:
            with send_lock:
                try:
                    sender.send(result)
                    return True
                except Exception:
                    pass
        return False
    from .native_webview_visibility import install_owned_visibility
    install_owned_visibility(window)
    from .native_restore_size import install_window_restore_size
    install_window_restore_size(window)

    def _close_owned_for_tray(supplied_token, needs_confirmation=True, window_request=False, *,
                             prepare_vault=False, prepare_network=False, window_serial=None, close_generation=0):
        nonlocal window_offer
        # The native executor puts a response only when a method returns a
        # non-None value, or "dialog" occurs in its __name__. Keep BOTH parts
        # of this contract: this name contains no "dialog", and every path
        # returns None. Restores/getters must never consume a stray response.
        if (not _valid_token(supplied_token)
                or not hmac.compare_digest(supplied_token, token)):
            return None
        with dispatch_lock:
            if type(close_generation) is not int or close_generation != generation:
                return None  # A previously queued close must not act after a fallback.
            if window_serial is not None and (not window_request or type(window_serial) is not int
                    or window_offer is None or window_offer[0] != window_serial):
                return None
            if not gate.acquire(blocking=False):
                # The parent may hold an idle admission fence for this request.
                send('failed')
                return None
            if window_offer is not None:
                window_offer[1].set()
                window_offer = None
        return _run_owned_close(needs_confirmation, window_request,
                                prepare_vault=prepare_vault, prepare_network=prepare_network)

    def _run_owned_close(needs_confirmation, window_request, *,
                         prepare_vault=False, prepare_network=False, fallback_generation=None):
        nonlocal next_serial
        outcome = 'failed'
        try:
            if window.events.closed.is_set():
                outcome = 'closed'
            elif any(candidate is window for candidate in webview.windows):
                previous = window.confirm_close
                old_title = None
                try:
                    if not window_request:
                        window.show()
                        window.restore()
                    if window_request or needs_confirmation is not False:
                        mode = (needs_confirmation if window_request else
                                ('active' if needs_confirmation == 'active' else
                                 'unknown' if needs_confirmation else 'idle'))
                        answer=_confirm_exit(window, active={'active': True, 'idle': False}.get(mode))
                        if answer is not True:
                            outcome = 'cancelled' if answer is False else 'failed'
                            return None
                    if prepare_network:
                        next_serial += 1
                        serial = next_serial
                        with network_result_lock:
                            network_result_event.clear()
                            network_result[:] = [serial, None]
                        old_title = window.title
                        window.set_title('終了しています… 処理中の通信を待っています')
                        send(('prepare_network_close', serial))
                        network_result_event.wait(NETWORK_DRAIN_TIMEOUT + 1)
                        with network_result_lock:
                            ready = network_result[1]
                            network_result[:] = [None, None]
                        if ready is not True:
                            window.set_title('PixivVault（通信完了後に、もう一度終了してください）')
                            old_title = None
                            outcome = 'network_busy'
                            return None
                    if prepare_vault:
                        vault_close_ready.clear()
                        send('prepare_vault_close')
                        if not vault_close_ready.is_set():
                            if old_title is None:
                                old_title = window.title
                            window.set_title('終了しています… 借用アカウントの更新結果を保存しています')
                            # Give the parent's 12-second wait time to report
                            # over the native command queue before closing.
                            vault_close_ready.wait(VAULT_SHUTDOWN_TIMEOUT + 1)
                    if fallback_generation is not None:
                        # The user's existing confirmation already accepted
                        # the unknown-state exit. A wedged destroy must not
                        # prevent this owned child from ending.
                        arm_owned_child_exit()
                    window.confirm_close = False
                    allow_close[0] = True
                    try:
                        window.destroy()
                    finally:
                        allow_close[0] = False
                    outcome = 'closed' if window.events.closed.is_set() else 'failed'
                finally:
                    if not window.events.closed.is_set():
                        window.confirm_close = previous
                        if old_title is not None:window.set_title(old_title)
        except Exception:
            outcome = 'failed'
        finally:
            # A reply permits the parent to submit another request. Release
            # first, otherwise a fast retry can be silently discarded.
            if fallback_generation is None:
                gate.release()
                send(outcome)
            else:
                try:
                    # Enqueue the cancellation before a fresh title-bar press.
                    # The parent uses it only to clear a now-retired dispatch.
                    send(('window_fallback_result', fallback_generation, outcome))
                finally:
                    gate.release()
        return None

    def _recover_if_unclaimed(serial, settled):
        nonlocal generation, window_offer
        settled.wait(_WINDOW_DISPATCH_TIMEOUT)
        with dispatch_lock:
            if window_offer is None or window_offer[0] != serial:
                return
            window_offer = None
            if not gate.acquire(blocking=False):
                return
            # Invalidate all queued closes from the generation before this
            # direct child confirmation, including an unprocessed tray close.
            generation += 1
            fallback_generation = generation
        # No UI action occurred before this claim. Use the existing owned-form
        # confirmation with the honest unknown state; never touch STOP/storage.
        _run_owned_close('unknown', True, fallback_generation=fallback_generation)

    def _restore_owned_for_tray(supplied_token):
        if (not _valid_token(supplied_token)
                or not hmac.compare_digest(supplied_token, token)
                or not gate.acquire(blocking=False)):
            return None
        try:
            if (window.events.closed.is_set()
                    or not any(candidate is window for candidate in webview.windows)):
                return None
            # NiceGUI's executor starts a separate thread per queued method.
            # Keep show/restore in THIS method: two proxy calls can race.
            # WinForms may cache Normal while hidden without clearing the
            # HWND's iconic state, and Show then restores that Minimized state.
            # Make the same owned window visible before restoring it.
            window.show()
            if not window.events.closed.is_set():
                window.restore()
        except Exception:
            # Keep the tray available for an explicit retry. No private token
            # or native exception is logged or returned via response_queue.
            pass
        finally:
            gate.release()
        return None

    setattr(window, _METHOD, _close_owned_for_tray)
    setattr(window, _RESTORE_METHOD, _restore_owned_for_tray)
    setattr(window, _VAULT_CLOSE_READY, _vault_ready)
    setattr(window, _NETWORK_CLOSE_READY, _network_ready)
    closing = getattr(window.events, 'closing', None)
    if sender is not None and closing is not None:
        def on_closing():
            nonlocal next_window_serial, window_offer
            if allow_close[0]:
                return True
            with dispatch_lock:
                if gate.locked() or window_offer is not None:
                    return False
                next_window_serial += 1
                serial = next_window_serial
                settled = Event()
                window_offer = (serial, settled)
                close_generation = generation
            def offer():
                if not send(('close_request', serial, close_generation)):
                    settled.set()  # A broken pipe needs no timeout.
            Thread(target=offer, daemon=True).start()
            Thread(target=_recover_if_unclaimed, args=(serial, settled), daemon=True).start()
            return False
        window.events.closing += on_closing
    send('ready')
    return None


def send_owned_tray_exit(app, token, needs_confirmation=True, *, prepare_vault=False, prepare_network=False,
                         close_generation=0):
    return _send_owned_tray_method(app, token, _METHOD, needs_confirmation,
                                   prepare_vault=prepare_vault, prepare_network=prepare_network,
                                   close_generation=close_generation)


def send_owned_tray_restore(app, token):
    return _send_owned_tray_method(app, token, _RESTORE_METHOD)


def send_owned_window_exit(app, token, needs_confirmation, *, prepare_vault=False, prepare_network=False,
                           close_generation=0, window_serial=None):
    return _send_owned_tray_method(app, token, _METHOD, needs_confirmation,
                                   window_request=True, prepare_vault=prepare_vault, prepare_network=prepare_network,
                                   close_generation=close_generation, window_serial=window_serial)


def send_owned_vault_close_ready(app, token):
    return _send_owned_tray_method(app, token, _VAULT_CLOSE_READY)


def send_owned_network_close_ready(app, token, serial, ready):
    return _send_owned_tray_method(app, token, _NETWORK_CLOSE_READY, network_result=(serial, ready))


def _send_owned_tray_method(app, token, method, needs_confirmation=None, *,
                            window_request=False, prepare_vault=False, prepare_network=False, network_result=(),
                            close_generation=0, window_serial=None):
    """Queue one allowlisted method to this app's existing native owner."""
    if not _valid_token(token) or method not in (_METHOD, _RESTORE_METHOD, _VAULT_CLOSE_READY, _NETWORK_CLOSE_READY):
        return False
    from nicegui import core
    from nicegui.native import native

    if app is not core.app or getattr(app.native, "main_window", None) is None:
        return False
    start_args = app.native.start_args
    if (start_args.get("func") is not install_owned_tray_exit
            or not isinstance(start_args.get("args"), tuple)
            or not start_args["args"] or start_args["args"][0] != token):
        return False
    command_queue = native.method_queue
    if command_queue is None:
        return False
    try:
        # WindowProxy lacks a public no-response custom-method API in 3.18.
        # Scope this pinned-version dependency to its existing queue protocol.
        args = ((token, needs_confirmation, True) if window_request else (token, needs_confirmation)) if method == _METHOD else (token,)
        if method == _NETWORK_CLOSE_READY:
            args += network_result
        kwargs = {'prepare_vault': True} if prepare_vault else {}
        if prepare_network:
            kwargs['prepare_network'] = True
        if close_generation:
            kwargs['close_generation'] = close_generation
        if window_serial is not None:
            kwargs['window_serial'] = window_serial
        command_queue.put_nowait((method, args, kwargs))
    except Exception:
        return False
    return True
