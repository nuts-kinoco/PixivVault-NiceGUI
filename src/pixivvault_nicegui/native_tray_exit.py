"""Tray close/restore commands for the single owned native window.

NiceGUI 3.18 forwards callable startup hooks through its spawn boundary. The
hook adds fixed methods to this application's Window instance, never a class or
framework source. The parent uses the existing native command queue without a
response waiter. A dedicated pipe reports the outcome without sharing NiceGUI responses.
"""
from __future__ import annotations

import hmac
import re
from threading import Event, Lock, RLock, Timer

from .external_vault import VAULT_SHUTDOWN_TIMEOUT
from .native_get_drain import NETWORK_DRAIN_TIMEOUT

_METHOD = "_pixivvault_request_tray_exit"
_RESTORE_METHOD = "_pixivvault_request_tray_restore"
_VAULT_CLOSE_READY = "_pixivvault_vault_close_ready"
_NETWORK_CLOSE_READY = "_pixivvault_network_close_ready"
_WINDOW_DISPATCH_TIMEOUT = 3.0
_DISPATCH_RETRY_TITLE = 'PixivVault（終了操作に応答がありません。もう一度×を押してください）'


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


def _run_owned_ui(window, callback):
    """Run a title update on the owned WinForms thread."""
    form = getattr(window, 'native', None)
    if form is not None and form.InvokeRequired:
        from System import Action
        form.Invoke(Action(callback))
    else:
        callback()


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
    dispatch_lock = Lock()
    dispatch = [None, None]
    retry_notice_serial = None
    retry_restore_title = None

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

    def _dispatch_expired(serial):
        nonlocal retry_notice_serial
        # Only unclaimed window requests can expire. Once the child starts
        # confirmation, the existing drain / vault shutdown protocol owns it.
        with dispatch_lock:
            if dispatch[0] != serial:
                return
            dispatch[:] = [None, None]
            retry_notice_serial = serial
            # Order expiry before any newer click on the same pipe.
            send(('window_close_expired', serial))

        def publish():
            nonlocal retry_restore_title
            # This callback already owns the UI thread, so set_title does
            # not marshal again. The generation check and write are one step.
            with dispatch_lock:
                if (retry_notice_serial == serial and not gate.locked()
                        and not window.events.closed.is_set()):
                    if getattr(window, 'title', None) != _DISPATCH_RETRY_TITLE:
                        retry_restore_title = getattr(window, 'title', None)
                    window.set_title(_DISPATCH_RETRY_TITLE)

        try:
            _run_owned_ui(window, publish)
        except Exception:
            pass

    def _clear_retry_hint():
        if getattr(window, 'title', None) != _DISPATCH_RETRY_TITLE:
            return

        def clear():
            if window.title == _DISPATCH_RETRY_TITLE and not window.events.closed.is_set():
                window.set_title(retry_restore_title or 'PixivVault')
        try:
            _run_owned_ui(window, clear)
        except Exception:
            pass

    def _close_owned_for_tray(supplied_token, needs_confirmation=True, window_request=False, *,
                             prepare_vault=False, prepare_network=False, window_serial=None):
        nonlocal next_serial, retry_notice_serial
        # The native executor puts a response only when a method returns a
        # non-None value, or "dialog" occurs in its __name__. Keep BOTH parts
        # of this contract: this name contains no "dialog", and every path
        # returns None. Restores/getters must never consume a stray response.
        if (not _valid_token(supplied_token)
                or not hmac.compare_digest(supplied_token, token)):
            return None
        if window_serial is not None:
            if not window_request or type(window_serial) is not int or window_serial <= 0:
                return None
            with dispatch_lock:
                if dispatch[0] != window_serial:
                    # A timed-out command may still be delivered; it cannot
                    # display a prompt, perform a drain, or report against a newer close.
                    return None
                if not gate.acquire(blocking=False):
                    return None  # The watchdog will release this request.
                dispatch[1].cancel()
                dispatch[:] = [None, None]
                retry_notice_serial = None
        else:
            with dispatch_lock:
                obtained = gate.acquire(blocking=False)
                if obtained:
                    retry_notice_serial = None
            if not obtained:
                # Unnumbered tray calls keep their existing result contract.
                send('failed')
                return None
        outcome = 'failed'
        try:
            # Clear the previous hint before confirmation or drain sets a
            # newer title. No ownership lock spans the WinForms invoke.
            _clear_retry_hint()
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
            gate.release()
            send(outcome)
        return None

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
            nonlocal next_window_serial, retry_notice_serial
            if allow_close[0]:
                return True
            with dispatch_lock:
                if dispatch[0] is not None or gate.locked():
                    return False
                retry_notice_serial = None
                next_window_serial += 1
                serial = next_window_serial
                if send(('close_request', serial)):
                    timer = Timer(_WINDOW_DISPATCH_TIMEOUT, _dispatch_expired, args=(serial,))
                    timer.daemon = True
                    dispatch[:] = [serial, timer]
                    timer.start()
                    return False
            try:
                window.set_title('PixivVault（終了処理に接続できませんでした）')
            except Exception:
                pass
            return False
        window.events.closing += on_closing
    send('ready')
    return None


def send_owned_tray_exit(app, token, needs_confirmation=True, *, prepare_vault=False, prepare_network=False):
    return _send_owned_tray_method(app, token, _METHOD, needs_confirmation,
                                   prepare_vault=prepare_vault, prepare_network=prepare_network)


def send_owned_tray_restore(app, token):
    return _send_owned_tray_method(app, token, _RESTORE_METHOD)


def send_owned_window_exit(app, token, needs_confirmation, *, prepare_vault=False, prepare_network=False,
                           window_serial=None):
    return _send_owned_tray_method(app, token, _METHOD, needs_confirmation,
                                   window_request=True, prepare_vault=prepare_vault, prepare_network=prepare_network,
                                   window_serial=window_serial)


def send_owned_vault_close_ready(app, token):
    return _send_owned_tray_method(app, token, _VAULT_CLOSE_READY)


def send_owned_network_close_ready(app, token, serial, ready):
    return _send_owned_tray_method(app, token, _NETWORK_CLOSE_READY, network_result=(serial, ready))


def _send_owned_tray_method(app, token, method, needs_confirmation=None, *,
                            window_request=False, prepare_vault=False, prepare_network=False, network_result=(), window_serial=None):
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
        if window_serial is not None:
            kwargs['window_serial'] = window_serial
        command_queue.put_nowait((method, args, kwargs))
    except Exception:
        return False
    return True
