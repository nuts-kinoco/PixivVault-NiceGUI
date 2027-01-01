"""Bridge the owned NiceGUI native window to the original optional tray.

The x button keeps pywebview's confirmation. Tray exit sends a command to the owned child and waits for its real closed event before stopping
the tray. No optimistic app.shutdown call discards the recovery route.
"""
from importlib.util import find_spec
from secrets import token_hex
from threading import RLock, Thread
from multiprocessing import Pipe
from contextlib import ExitStack

from .desktop_integration import TrayController, PystrayFactory, _tray_failure, _tray_event
from .native_tray_exit import (
    configure_owned_tray_exit, release_owned_tray_exit, send_owned_tray_exit,
    send_owned_tray_restore, send_owned_window_exit,
    send_owned_vault_close_ready, send_owned_network_close_ready,
)



class NativeTrayBridge:
    def __init__(self,app,preferences,factory,services=None):
        self.app=app;self.closed=False;self.services=services;self._native_closed=False
        self._receiver,self._sender=Pipe(duplex=False)
        self.last_exit_result=None;self._child_ready=False;self._idle_lease=()
        self._exit_token=token_hex(32)
        self._exit_lock=RLock()
        self.exit_unconfirmed=False
        self._from_window=False
        self._window_offer = None
        self._last_window_serial = 0
        self._close_generation = 0
        self._network_fence=None
        self.restore_unconfirmed=False
        self.failed=not configure_owned_tray_exit(app.native,self._exit_token,self._sender)
        self.controller=TrayController(preferences,show=self.restore,hide=self.hide,
            request_shutdown=self.request_exit,factory=factory)
        self.controller.on_failure=self._tray_failed
        Thread(target=self._receive_results,daemon=True).start()
        app.native.on('shown',self.shown)
        app.native.on('minimized',self.minimized)
        app.native.on('closed',self._on_closed)
        _tray_event('bound')

    @property
    def available(self):
        return not self.closed and not self.failed and self.controller.icon is not None

    def _tray_failed(self):
        self.failed = True

    def shown(self,*_):
        if self.closed or self.failed:return
        _tray_event('shown')
        try:self.controller.start()
        except Exception as error:
            self._tray_failed()
            _tray_failure('factory', error)

    def minimized(self,*_):
        if self.closed:return
        self.controller.minimize()

    def restore(self):
        window=self.app.native.main_window
        if not self.closed and window is not None:
            try:
                accepted=send_owned_tray_restore(self.app,self._exit_token) is True
            except Exception:
                accepted=False
            self.restore_unconfirmed=not accepted
            return accepted
        return False

    def hide(self):
        window=self.app.native.main_window
        if not self.closed and window is not None:window.hide()

    def _try_idle_lease(self):
        """Fence new queue admissions only if every known queue is idle."""
        from .job_service import STATES, UNFINISHED
        owners=self._job_owners()
        if not owners:return ()
        with ExitStack() as stack:
            for owner in owners:stack.enter_context(owner._condition)
            if any(owner._closing or owner._closed or owner._fatal or owner._native_exit_freeze or owner._active is not None
                   or any(job.state not in STATES or job.state in UNFINISHED for job in owner._jobs.values())
                   for owner in owners):
                return ()
            for owner in owners:owner._native_exit_freeze=True
        return owners

    def hold_jobs_for_folder_switch(self, *, queued_owner=None, recovery_jobs=()):
        """Fence new work and return the sole running item, if one can finish safely.

        Queued jobs may be fenced only for one explicitly supported durable
        owner. Paused or ineligible rows remain with the original generation.
        """
        from .job_service import FOLDER_RESTORED, STATES, UNFINISHED

        with self._exit_lock:
            if self.closed or self._native_closed:
                return (), None, ()
            owners = self._job_owners()
            if not owners:
                return (), None, ()
            with ExitStack() as stack:
                for owner in owners:
                    stack.enter_context(owner._condition)
                active = None
                queued = []
                for owner in owners:
                    if owner._closing or owner._closed or owner._fatal or owner._native_exit_freeze:
                        return (), None, ()
                    if any(job.state not in STATES for job in owner._jobs.values()):
                        return (), None, ()
                    running_here = False
                    for job in owner._jobs.values():
                        if job.state not in UNFINISHED:
                            continue
                        if (owner is queued_owner and job.job_id in recovery_jobs
                                and (job.state, job.paused_from, job.error_code) ==
                                    ('paused', 'queued', FOLDER_RESTORED)):
                            queued.append(job)
                            continue
                        if (owner is queued_owner
                                and (job.state, job.paused_from) in (('queued', None), ('paused', 'queued'))
                                and job.attempt == 1 and not any((job.done, job.total, job.error_code, job.result))):
                            queued.append(job)
                            continue
                        if active is not None or job.state != 'running' or owner._active != (job.job_id, job.attempt):
                            return (), None, ()
                        active = owner, job
                        running_here = True
                    if owner._active is not None and not running_here:
                        return (), None, ()
                for owner in owners:
                    owner._native_exit_freeze = True
            return owners, active, tuple(queued)

    @staticmethod
    def folder_switch_ready(owners):
        """True only once a durable terminal state is confirmed for every owner."""
        from .job_service import STATES, UNFINISHED

        with ExitStack() as stack:
            for owner in owners:
                stack.enter_context(owner._condition)
            if any(owner._closing or owner._closed or owner._fatal or not owner._native_exit_freeze
                   or any(job.state not in STATES or job.state in {'paused', 'queued'}
                          for job in owner._jobs.values()) for owner in owners):
                # If the user pauses an active save, release the switch fence
                # so the original job can be resumed rather than deadlocked.
                return None
            return all(owner._active is None
                       and not any(job.state in UNFINISHED for job in owner._jobs.values())
                       for owner in owners)

    def hold_idle_jobs(self):
        with self._exit_lock:
            if self.closed or self._native_closed:
                return ()
            return self._try_idle_lease()

    def release_idle_jobs(self, owners):
        self._release_idle_lease(owners)

    def rebind(self, services):
        with self._exit_lock:
            self.services = services
            self.controller.preferences = services.preferences

    def _job_owners(self):
        from .job_service import JobService
        from .media_jobs import MediaJobs
        jobs=self.services.jobs if self.services is not None else None
        if isinstance(jobs, JobService):
            owners=(jobs,)
        elif isinstance(jobs, MediaJobs):
            owners=[]
            for owner in jobs.owners:
                if isinstance(owner, JobService):
                    owners.append(owner)
                else:
                    from .extension_application import ExtensionApplication
                    if not isinstance(owner, ExtensionApplication) or not isinstance(owner.jobs, JobService):
                        return ()
                    owners.append(owner.jobs)
            owners=tuple(owners)
        else:
            return ()
        if not owners or len({id(owner) for owner in owners}) != len(owners):return ()
        draining = getattr(self.services, '_draining_save_queues', ())
        return tuple(sorted(set(owners).union(draining), key=id))

    def _window_activity(self):
        owners=self._job_owners()
        if not owners:return 'unknown'
        with ExitStack() as stack:
            for owner in owners:stack.enter_context(owner._condition)
            if any(owner._closing or owner._closed or owner._fatal for owner in owners):return 'unknown'
            if any(owner._active is not None or any(job.state=='running' for job in owner._jobs.values())
                   for owner in owners):return 'active'
        return 'unknown'

    @staticmethod
    def _release_idle_lease(owners):
        with ExitStack() as stack:
            for owner in owners:stack.enter_context(owner._condition)
            for owner in owners:
                owner._native_exit_freeze=False
                owner._condition.notify_all()

    def request_exit(self):
        with self._exit_lock:
            # A tray factory/thread failure must not suppress the owned
            # window's ordinary confirmation and drain round-trip.
            if self.closed or (self.failed and not self._from_window):return False
            if not self._child_ready:
                self.exit_unconfirmed=True
                return False
            self.exit_unconfirmed=False
            try:
                self._idle_lease=self._try_idle_lease()
                vault=getattr(self.services, 'external_vault', None)
                options={'prepare_vault': True} if callable(getattr(vault, 'begin_shutdown', None)) else {}
                if getattr(self.services, 'managed_network_stop', None) is not None:
                    options['prepare_network'] = True
                if self._from_window:
                    state = 'idle' if self._idle_lease else self._window_activity()
                    accepted=send_owned_window_exit(
                        self.app, self._exit_token, state, window_serial=self._window_offer,
                        close_generation=self._close_generation, **options
                    ) is True
                else:
                    state = False if self._idle_lease else ('active' if self._window_activity() == 'active' else True)
                    accepted=send_owned_tray_exit(
                        self.app, self._exit_token, state,
                        **({'close_generation': self._close_generation} if self._close_generation else {}), **options
                    ) is True
            except Exception:
                accepted=False
            if not accepted:
                self.exit_unconfirmed=True
                self._release_idle_lease(self._idle_lease);self._idle_lease=()
            return accepted

    def _receive_results(self):
        while True:
            try:result=self._receiver.recv()
            except (EOFError,OSError):
                with self._exit_lock:
                    if not self.closed and self.last_exit_result != 'closed':
                        # The native closed event uses a separate channel and
                        # may still be in flight. EOF cannot prove cancellation
                        # or a failed close: keep any pending admission fence.
                        self.failed=True;self.exit_unconfirmed=True
                        self.last_exit_result='unconfirmed'
                return
            if (type(result) is tuple and len(result) == 2 and result[0] == 'prepare_network_close'
                    and type(result[1]) is int and result[1] > 0):
                from .native_get_drain import freeze_and_drain, release
                try:
                    fence = freeze_and_drain()
                except Exception:
                    fence = None
                with self._exit_lock:
                    if self.closed:
                        release(fence)
                        return
                    if fence is not None:
                        self._network_fence = fence
                    if not send_owned_network_close_ready(self.app, self._exit_token, result[1], fence is not None):
                        release(fence)
                        self._network_fence = None
                continue
            if result=='prepare_vault_close':
                with self._exit_lock:
                    if self.closed:return
                    vault=getattr(self.services, 'external_vault', None)
                try:
                    if vault is not None:
                        vault.begin_shutdown()
                        vault.wait_for_shutdown()
                finally:
                    send_owned_vault_close_ready(self.app,self._exit_token)
                continue
            if type(result) is tuple and len(result) == 3:
                kind, second, third = result
                with self._exit_lock:
                    if self.closed:
                        return
                    if (kind == 'close_request' and type(second) is int and second > self._last_window_serial
                            and type(third) is int and third == self._close_generation):
                        self._last_window_serial = second
                        self._from_window = True
                        self._window_offer = second
                        try:
                            self.controller.exit_from_tray()
                        finally:
                            self._window_offer = None
                            self._from_window = False
                    elif (kind == 'window_fallback_result' and type(second) is int
                          and second > self._close_generation and third in ('cancelled', 'failed', 'closed')):
                        self._close_generation = second
                        self.last_exit_result = third
                        self.exit_unconfirmed = third != 'cancelled'
                        if third != 'closed':
                            # The child invalidated the queued generation before
                            # confirming. A live drain cannot have owned its gate.
                            self._release_idle_lease(self._idle_lease)
                            self._idle_lease = ()
                            self.controller.exit_request_unconfirmed()
                continue
            if result not in ('ready','cancelled','failed','network_busy','closed'):continue
            with self._exit_lock:
                if self.closed:return
                if result=='ready':
                    self._child_ready=True
                    # The child now owns a duplicated writer. Closing ours lets
                    # EOF reveal child/channel loss instead of waiting forever.
                    self._sender.close()
                    continue
                self.last_exit_result=result
                if result in ('cancelled','failed','network_busy'):
                    from .native_get_drain import release
                    release(self._network_fence)
                    self._network_fence = None
                    self._release_idle_lease(self._idle_lease);self._idle_lease=()
                    self.exit_unconfirmed=result!='cancelled'
                    self.controller.exit_request_unconfirmed()

    def _on_closed(self,*_):
        with self._exit_lock:
            self._native_closed=True
        self.close()

    def close(self,*_):
        with self._exit_lock:
            if not self._native_closed:return
            if self.closed and self.controller.icon is None:return
            self.closed=True
            release_owned_tray_exit(self.app.native,self._exit_token,self._sender)
        self.controller.complete_close()
        self._sender.close()
        self._receiver.close()


class _DefaultTrayPreferences:
    """Use the existing default when no persistent preference store is bound."""
    def get_setting(self, key, default=None):
        return default


class _NoTrayFactory:
    def __call__(self, *_):
        return None


def bind_native_tray(app,preferences,*,factory=None,services=None):
    if preferences is None:
        preferences = _DefaultTrayPreferences()
    if factory is None:
        if find_spec('pystray') is None:
            factory=_NoTrayFactory()
        else:
            factory=PystrayFactory()
    return NativeTrayBridge(app,preferences,factory,services)
