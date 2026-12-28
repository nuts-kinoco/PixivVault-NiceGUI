"""Apply a saved first-use profile in the existing application and window."""

import asyncio
import logging
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
import sqlite3
import traceback
from threading import Event
from .crash_evidence import record_startup_phase
from .saved_media_guard import MediaVerificationState

from .managed_network_stop_startup import retry_startup_lock, startup_lock_deadline
from .managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding,
)
from .native_profile import (
    FOLDER_ERRORS, JOBS_BUSY, NativeProfileConflict, NativeProfileError, NativeSaveDestinationHeld, NativeSaveWriter,
    ROOT_NAMES, FolderRejection, _assert_chain, _existing, folder_error_message, plain_storage_message,
    default_save_parent, previous_save_parents_after_change, provision_storage, validate_new_save_parent_length,
)
from .native_save_drain import SaveRootLeaseUnavailable
from .native_startup import validate_profile_boundaries
from .services import _APP_KEY


def _warn_folder_failure(error):
    last = traceback.extract_tb(error.__traceback__)[-1]
    logging.getLogger(__name__).warning('Save generation activation failed at %s:%s (%s)',
                                        last.name, last.lineno, type(error).__name__)


def _folder_rejection(error):
    if isinstance(error, SaveRootLeaseUnavailable):
        return FolderRejection(
            '保存先への書き込みを確保できません。同じ保存先を使う PixivVault が開いていれば、'
            '作業を終えて通常終了してから、もう一度選んでください。')
    if isinstance(error, NativeProfileError):
        return FolderRejection(plain_storage_message(str(error)) + '別のフォルダを選んでください。')
    _warn_folder_failure(error)
    return None


class NativeMediaStartup:
    """One per native launch. Verify priority scope first, then finish full checks in background."""

    PRIORITY_WORK_LIMIT = 24
    BG_WORK_CHUNK_SIZE = 4
    BG_YIELD_SECONDS = 0.02

    def __init__(self, *, priority_limit=None, chunk_size=None, yield_seconds=None):
        self.checks = []
        self.background_steps = []
        self.starts = []
        self.task = None
        self.background_task = None
        self.ready = False
        self.failed = False
        self.background_done = False
        self.background_failed = False
        self.background_cancelled = False
        self._failure_reason = None
        self._stop_background = Event()
        self.priority_limit = self.PRIORITY_WORK_LIMIT if priority_limit is None else priority_limit
        self.chunk_size = self.BG_WORK_CHUNK_SIZE if chunk_size is None else chunk_size
        self.yield_seconds = self.BG_YIELD_SECONDS if yield_seconds is None else yield_seconds
        self.priority_verified_ids = ()
        self.deferred_work_ids = ()
        self.background_verified_count = 0
        self.background_unreadable = ()
        self.media_verification = MediaVerificationState(initializing=True)

    def start(self, services):
        if self.task is None and not services.closing:
            self.task = asyncio.create_task(self._recover(services))
            services.native_profile.start_startup_auth_check()
        return self.task

    def cancel_background(self):
        self._stop_background.set()

    def settings_generation(self, services):
        """A successful verification result belongs to this launch's media generation."""
        return self.media_verification if self.settings_block_reason(services) is None else None

    def settings_block_reason(self, services):
        """Return a fixed category without exposing data from the failing check."""
        if services.closing or getattr(services, 'media_startup', None) is not self:
            return 'generation_changed'
        if self.background_cancelled or self._stop_background.is_set():
            return 'interrupted'
        if self.failed or self.background_failed:
            return self._failure_reason or 'priority_failed'
        if not self.ready or not self.background_done:
            return 'verifying'
        if not self.media_verification.all_settled():
            return 'result_incomplete'
        if getattr(getattr(services, '_retained_ugoira', None), 'startup_failures', 0):
            return 'current_media_unknown'
        return None

    @staticmethod
    def _check_failure_reason(error, stage):
        if isinstance(error, TimeoutError) or getattr(error, 'verification_timeout', False):
            return 'timeout'
        if isinstance(error, PermissionError) or getattr(error, 'verification_permission', False):
            return 'permission'
        return stage

    def _fail_background(self, services):
        if services.closing:
            return
        self.ready = False
        self.media_verification.fail()
        if not self.failed:
            self.failed = True
            from .shared_events import emit_shared
            emit_shared(services, '保存データを確認できませんでした。保存先を確認して再起動してください。', level='error')

    @staticmethod
    def _record_library_snapshot(services, stage):
        snapshot = getattr(services, 'library', None)
        works = getattr(snapshot, 'works', None)
        record_startup_phase(stage, count=len(works) if type(works) is tuple else None)

    async def _recover(self, services):
        bg_factories = ()
        deferred_ids = ()
        try:
            if services.closing:
                return
            record_startup_phase('media_start')
            writer = getattr(services, 'managed_downloads', None)
            if writer is not None:
                writer._media_verification = self.media_verification
            # These owners have disjoint roots. Drain every thread even if
            # another check fails, before allowing shutdown to close owners.
            results = await asyncio.gather(*(asyncio.to_thread(check) for check in self.checks),
                                           return_exceptions=True)
            if services.closing:
                return
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            record_startup_phase('library_first_begin')
            startup_refresh = getattr(services, 'refresh_library_snapshot_startup', None)
            if callable(startup_refresh):
                priority_ids, deferred_ids = await startup_refresh(priority_limit=self.priority_limit)
                self.priority_verified_ids = tuple(priority_ids)
                self.deferred_work_ids = tuple(deferred_ids)
            else:
                await services.refresh_library_snapshot()
            if services.closing:
                return
            self._record_library_snapshot(services, 'library_first_published')
            self.media_verification.finish_initialization()
            schedule_unread = getattr(services, 'schedule_unread_initialization', None)
            if callable(schedule_unread):
                schedule_unread()
            for start in self.starts:
                start()
            self.ready = True
            bg_factories = tuple(self.background_steps)
            retained = getattr(services, '_native_saved_artworks', None)
            retained_pending = retained is not None and retained.has_startup_snapshot
            if (deferred_ids or bg_factories or retained_pending) and not self._stop_background.is_set() and not services.closing:
                self.background_task = asyncio.create_task(
                    self._run_background(services, deferred_ids, bg_factories))
            elif self._stop_background.is_set() or services.closing:
                self.background_cancelled = True
                record_startup_phase('media_initial_interrupted')
                self._fail_background(services)
            else:
                self.background_done = True
                self._record_library_snapshot(services, 'library_final_reused')
                notify = getattr(services, '_log_managed_unreadable', None)
                if callable(notify):
                    notify()
        except Exception as error:
            # Never promote a partially verified library or enable dependent actions.
            record_startup_phase('media_initial_interrupted')
            self._failure_reason = self._check_failure_reason(error, 'priority_failed')
            self.media_verification.fail()
            self.failed = True
        finally:
            self.checks.clear()
            self.background_steps.clear()
            self.starts.clear()

    async def _run_background(self, services, deferred_ids, bg_factories):
        stop_check = lambda: self._stop_background.is_set() or services.closing
        failure_reason = 'background_failed'
        record_startup_phase('background_begin', count=len(deferred_ids))
        try:
            if deferred_ids:
                chunk_size = max(1, int(self.chunk_size))
                verify_chunk = getattr(services, 'verify_managed_works_chunk', None)
                if not callable(verify_chunk):
                    raise RuntimeError('startup media verifier is unavailable')
                for idx in range(0, len(deferred_ids), chunk_size):
                    if stop_check():
                        self.background_cancelled = True
                        return
                    chunk = deferred_ids[idx:idx + chunk_size]
                    is_last = idx + chunk_size >= len(deferred_ids)
                    flush_now = is_last or ((idx // chunk_size) % 4 == 3)
                    verified, unreadable, interrupted = await asyncio.to_thread(
                        verify_chunk, chunk, stop_check=stop_check, flush=flush_now)
                    self.background_verified_count += verified
                    self.background_unreadable += tuple(unreadable)
                    if interrupted or stop_check():
                        self.background_cancelled = True
                        return
                    if verified != len(chunk):
                        failure_reason = 'result_incomplete'
                        raise RuntimeError('startup media result is incomplete')
                    if not is_last and self.yield_seconds > 0:
                        await asyncio.sleep(self.yield_seconds)
            for factory in bg_factories:
                if stop_check():
                    self.background_cancelled = True
                    return
                steps = factory()
                for step in steps:
                    if stop_check():
                        self.background_cancelled = True
                        return
                    await asyncio.to_thread(step, stop_check)
                    if stop_check():
                        self.background_cancelled = True
                        return
                    if self.yield_seconds > 0:
                        await asyncio.sleep(self.yield_seconds)
            failure_reason = 'publication_failed'
            finish_retained = getattr(services, 'finish_retained_artwork_startup', None)
            retained_finished = (not stop_check() and callable(finish_retained)
                                 and await asyncio.to_thread(finish_retained))
            if not stop_check():
                record_startup_phase('background_verified', count=self.background_verified_count)
            if (deferred_ids or retained_finished) and not stop_check():
                try:
                    record_startup_phase('library_final_begin')
                    await services.refresh_library_snapshot()
                except RuntimeError:
                    if stop_check():
                        self.background_cancelled = True
                        return
                    raise
                if not stop_check():
                    self._record_library_snapshot(services, 'library_final_published')
            elif not stop_check():
                self._record_library_snapshot(services, 'library_final_reused')
            if stop_check():
                self.background_cancelled = True
                return
            self.background_done = True
            record_startup_phase('background_ready', count=self.background_verified_count)
            notify = getattr(services, '_log_managed_unreadable', None)
            if callable(notify):
                notify()
            history = getattr(services, '_native_saved_artworks', None)
            retained = getattr(services, '_retained_ugoira', None)
            if getattr(history, 'unavailable_count', 0) or getattr(retained, 'startup_unavailable', 0):
                from .shared_events import emit_shared
                emit_shared(services, '一部の旧保存先を確認できませんでした。現在の保存先は利用できます。', level='warning')
            novel_notice = getattr(services, 'novel_startup_notice', lambda: '')()
            if novel_notice:
                from .shared_events import emit_shared
                emit_shared(services, novel_notice, level='warning')
        except asyncio.CancelledError:
            self._stop_background.set()
            self.background_cancelled = True
            raise
        except Exception as error:
            if stop_check():
                self.background_cancelled = True
            else:
                self._failure_reason = self._check_failure_reason(error, failure_reason)
                self.background_failed = True
        finally:
            if self.background_failed or self.background_cancelled:
                record_startup_phase('background_interrupted', count=self.background_verified_count)
                self._fail_background(services)
            writer = getattr(services, 'managed_downloads', None)
            flush = getattr(writer, 'flush_verify_cache', None)
            if callable(flush) and not getattr(writer, 'closed', False):
                try:
                    await asyncio.to_thread(flush)
                except Exception:
                    pass
            ugoira = getattr(services, 'ugoira', None)
            u_flush = getattr(ugoira, 'flush_verify_cache', None)
            if callable(u_flush) and not getattr(ugoira, '_closed', False):
                try:
                    await asyncio.to_thread(u_flush)
                except Exception:
                    pass

            if self.background_done and not (self.background_failed or self.background_cancelled):
                record_startup_phase('background_drained', count=self.background_verified_count)

    async def drain(self, *, include_background: bool = False):
        if self.task is not None:
            await asyncio.shield(self.task)
        if include_background and self.background_task is not None:
            await asyncio.shield(self.background_task)

    async def drain_background(self):
        await self.drain(include_background=True)


class NativeProfileActivation:
    def __init__(self, app, binding, options):
        self.app = app
        self.binding = binding
        self.options = options
        self._transition = asyncio.Lock()
        self._stopping = False
        self._folder_switch_task = None
        self._folder_shutdown_cleanup = ExitStack()

    @contextmanager
    def _folder_switch_lease(self, lease):
        try:
            yield lease
        finally:
            if self._stopping or self.binding._closed:
                # A batch reservation can be released only after its owner closes.
                # Keep it even if closing the owner times out.
                self._folder_shutdown_cleanup.callback(lease.close)
            else:
                lease.close()

    def _release_folder_jobs(self, tray, owners):
        if not self._stopping and not self.binding._closed:
            tray.release_idle_jobs(owners)

    def current_services(self):
        return getattr(self.app.state, _APP_KEY)

    def _folder_change_pending(self):
        return self._folder_switch_task is not None and not self._folder_switch_task.done()

    def media_catalog(self):
        return self.current_services().images

    async def build_page(self):
        from nicegui import ui
        from .ui.shell import build_demo_page

        async with self._transition:
            if self._folder_switch_task is None and self.binding.launch_snapshot.save_drain is not None:
                self._folder_switch_task = asyncio.create_task(self._recover_save_generation())
            if self.current_services().closing:
                ui.label('保存した設定を反映できませんでした。設定を確認してください。')
                self.binding.create_view().build()
            else:
                client = ui.context.client
                client.pixivvault_profile_page = ui.element('div').classes('contents')
                # Register the page owner before any per-shell view hooks.
                def close_current_shell():
                    shell = getattr(client, 'pixivvault_shell', None)
                    if shell is not None:
                        shell.close()

                client.on_delete(close_current_shell)
                with client.pixivvault_profile_page:
                    build_demo_page(track_client=False)

    def _settings_for(self, snapshot, *, expected=None):
        from .pixiv_read_client import _read_cookies

        binding = self.binding
        scope = binding.managed_network_stop_scope
        shared = binding.shared_network_stop_scope
        deadline = startup_lock_deadline()
        with binding.store.pinned_snapshot() as current:
            if current != (snapshot if expected is None else expected):
                raise NativeProfileConflict('別の画面で設定が変更されました。')
            values = binding.store.native_kwargs(snapshot)
            validate_profile_boundaries(binding.store.root, snapshot, values)
            shared._check_owner()
            if snapshot.cookie_file is not None:
                _read_cookies(snapshot.cookie_file)
            if snapshot.save_parent is not None:
                retry_startup_lock(lambda: prepare_native_storage_binding(scope, snapshot.save_parent),
                                   deadline=deadline)
            provision_storage(snapshot, binding.store.root)
            if snapshot.save_parent is not None:
                retry_startup_lock(lambda: bind_new_native_storage(scope, snapshot.save_parent),
                                   deadline=deadline)
            if snapshot.save_parent is not None or snapshot.cookie_file is not None:
                from .managed_network_stop_startup import attach_selected_histories

                retry_startup_lock(lambda: attach_selected_histories(shared, (
                    ('images', values.get('pixiv_download_root')),
                    ('novel', values.get('novel_download_root')),
                    ('ugoira', values.get('ugoira_root')))), deadline=deadline)
        return values

    def _replace(self, snapshot, values, previous, *, expected=None, lease=None, recovery=None, sidecars=None):
        from .bootstrap import register_pages
        binding = self.binding
        # Launch options stay fixed. All profile-derived options are supplied
        # afresh, including fields that this save cleared.
        options = dict(self.options)
        for field in (*ROOT_NAMES, *self._profile_options):
            options.pop(field, None)
        options.update(values, startup_stop_deadline=startup_lock_deadline())
        startups = []
        with binding.store.pinned_snapshot() as current:
            if current != (snapshot if expected is None else expected):
                raise NativeProfileConflict('別の画面で設定が変更されました。')
            if expected is not None:
                options.update(_runtime_startups=startups, _save_snapshot=snapshot, _save_lease=lease,
                               _save_sidecars=sidecars)
                from .native_save_drain import confirmed_queued_jobs
                token = confirmed_queued_jobs.set(recovery)
                try:
                    return register_pages(**options), startups
                finally:
                    confirmed_queued_jobs.reset(token)
            old_snapshot = binding.launch_snapshot
            binding.launch_snapshot = snapshot
            try:
                options.update(_runtime_startups=startups, _previous_services=previous)
                replacement = register_pages(**options)
            except BaseException:
                binding.launch_snapshot = old_snapshot
                raise
        return replacement, startups

    _profile_options = (
        'pixiv_cookie_file', 'library_readonly_db', 'library_image_root',
        'novel_download_root',
        'similarity_model_file', 'similarity_provider', 'similarity_auto',
    )

    @contextmanager
    def _hold_idle_jobs(self, services):
        engine = getattr(services, 'batch_runs', None)
        # Reserve admission, not just a snapshot of the media jobs. An author
        # run can be active while waiting between authors with no queued jobs.
        reserve = engine.reserve_idle_for_profile() if engine is not None else nullcontext(True)
        with reserve as batch_idle:
            if not batch_idle:
                yield False
                return
            if services.jobs is None or services.closed:
                yield True
                return
            tray = services.tray
            lease = tray.hold_idle_jobs() if tray is not None else ()
            try:
                yield bool(lease)
            finally:
                if lease:
                    tray.release_idle_jobs(lease)

    async def convert_storage(self, expected_revision):
        async with self._transition:
            services = self.current_services()
            if (self._stopping or services.closing or self.binding._closed or
                    self.binding.store.snapshot().revision != expected_revision):
                return '保存先を再確認してください。'
            storage = getattr(services.managed_downloads, 'author_storage', None)
            if storage is None:
                return '保存先とアカウントを設定してください。'
            with self._hold_idle_jobs(services) as idle:
                if not idle or services.batch_run_active():
                    return JOBS_BUSY
                result = await asyncio.to_thread(storage.convert)
                await services.refresh_library_snapshot()
                return result

    def _preflight_save_folder(self, original, destination):
        """Check/adopt the new target's valid setup intent before profile CAS."""
        binding = self.binding
        with binding.store.pinned_snapshot() as current:
            if current != original:
                raise NativeProfileConflict('別の画面で設定が変更されました。')
            if destination != current.save_parent:
                validate_new_save_parent_length(destination)
            binding.store.assert_save_destination_available(destination)
            candidate = replace(current, save_parent=destination)
            values = binding.store.native_kwargs(candidate)
            validate_profile_boundaries(binding.store.root, candidate, values)
            binding.shared_network_stop_scope._check_owner()
            if original.save_parent is not None and destination != original.save_parent:
                # A folder change cannot create a new admission path around a
                # STOP or an unconfirmed shared request.
                from .managed_network_stop_startup import selected_history_guard
                with selected_history_guard(binding.shared_network_stop_scope):
                    binding.managed_network_stop_scope.require_allowed()
            if destination is not None:
                retry_startup_lock(lambda: prepare_native_storage_binding(
                    binding.managed_network_stop_scope, destination),
                    deadline=startup_lock_deadline())

    async def recover_folder_queue(self, expected_revision):
        """User-invoked recovery proof only; restored jobs start paused."""
        from . import native_queue_handoff as queue_plan
        from .managed_network_stop_gate import ManagedNetworkStopped

        async with self._transition:
            binding = self.binding
            services = self.current_services()
            status = binding.auth_status.status
            if (self._stopping or binding._closed or not status.ok or not status.user_id
                    or (self._folder_switch_task is not None and not self._folder_switch_task.done())):
                return False, '保存待ちを確認できません。現在の認証状態または取得停止を確認してください。'
            try:
                snapshot = binding.store.snapshot()
                if snapshot.revision != expected_revision or snapshot.queued_save_handoff is None:
                    return False, '設定が変わりました。開き直して確認してください。'
                token = snapshot.queued_save_handoff
                source, destination, rows, sealed = await asyncio.to_thread(queue_plan.explicit_recovery_plan,
                    binding.store.root, token, snapshot.save_parent, status.user_id)
                new_is_selected = snapshot.save_parent == destination
            except (OSError, ValueError, TypeError):
                return False, '旧先と引継ぎ原票の一致を証明できません。取得は始めず、原票を残しています。'
            engine = getattr(services, 'batch_runs', None)
            reserve = engine.reserve_idle_for_profile() if engine is not None else nullcontext(True)
            with ExitStack() as lease:
                if not lease.enter_context(reserve) or services.tray is None or services.static_jobs is None:
                    return False, JOBS_BUSY
                owners, active, pending = services.tray.hold_jobs_for_folder_switch(
                    queued_owner=services.static_jobs, recovery_jobs={row['job'] for row in rows})
                if not owners:
                    return False, JOBS_BUSY
                lease.callback(services.tray.release_idle_jobs, owners)
                if active is not None or any(job.error_code != 'folder_restored_paused' for job in pending):
                    return False, JOBS_BUSY

                def check_stable():
                    if self._stopping or binding.store.snapshot() != snapshot or binding.auth_status.status != status:
                        raise NativeProfileConflict('recovery owner changed')
                    binding.shared_network_stop_scope.require_allowed()
                    binding.managed_network_stop_scope.require_allowed()
                    if queue_plan.explicit_recovery_plan(binding.store.root, token, snapshot.save_parent,
                                                        status.user_id) != (source, destination, rows, sealed):
                        raise NativeProfileConflict('recovery proof changed')

                def record_restored():
                    queue_plan.mark(binding.store.root, token, 'restored')

                def restore():
                    check_stable()
                    scope = binding.managed_network_stop_scope
                    if new_is_selected:
                        with (queue_plan.current_new_queue_has_no_claims(services.static_jobs, destination, scope, rows),
                              queue_plan.exclusive_old_queue_restore(source, scope, rows,
                                                                    account=status.user_id, sealed=sealed) as old_commit):
                            check_stable()
                            old_commit()
                            record_restored()
                            # Keep the token fenced while changing the setting
                            # and reopening the old owner. A new process can
                            # continue the same explicit recovery if interrupted.
                            check_stable()
                            return binding.store.update(expected_revision=snapshot.revision, save_parent=source,
                                previous_save_parents=previous_save_parents_after_change(snapshot, source),
                                queued_save_handoff=token, _returning_to_source=True)
                    with queue_plan.new_queue_has_no_claims(destination, scope, rows):
                        check_stable()
                        services.restore_native_folder_queue(rows, account=status.user_id, on_restored=record_restored)
                        check_stable()
                        return binding.store.update(expected_revision=snapshot.revision, queued_save_handoff=None)

                try:
                    restored = await asyncio.to_thread(restore)
                except ManagedNetworkStopped:
                    return False, '取得停止中です。保存待ちと原票はそのままです。'
                except Exception:
                    return False, '新しい保存先に同じ仕事がないことを確認できません。取得は始めず、原票を残しています。'
                if new_is_selected:
                    previous = services
                    binding._applying_profile = True
                    try:
                        await previous.drain_startup_discovery()
                        await binding.drain_profile_checks()
                        await asyncio.to_thread(previous.close)
                        binding.reset_profile_reader()
                        services = await self._reopen_services(restored, previous)
                        # If STOP or a later settings change occurs here the
                        # old owner stays locked by the same durable token.
                        def finish_restore():
                            scope = binding.managed_network_stop_scope
                            with queue_plan.new_queue_has_no_claims(destination, scope, rows):
                                binding.shared_network_stop_scope.require_allowed()
                                scope.require_allowed()
                                if queue_plan.explicit_recovery_plan(binding.store.root, token, source,
                                                                    status.user_id) != (source, destination, rows, sealed):
                                    raise NativeProfileConflict('recovery receipt is unavailable')
                                return binding.store.update(expected_revision=restored.revision,
                                                            queued_save_handoff=None)
                        settled = await asyncio.to_thread(finish_restore)
                    except Exception:
                        binding.set_profile_notice('元の保存先に切り替えました。保存待ちは保留です。'
                            '起動し直して設定から保存待ちを確認できます。', tone='warning')
                        self._reload_shells(previous)
                        return False, '元の保存先に切り替えました。保存待ちは保留のままです。'
                    finally:
                        binding._applying_profile = False
                    restored = settled
                    self._reload_shells(previous)
                binding.launch_snapshot = restored
                binding._auth_profile_revision = restored.revision
                services._native_handoff_targets = frozenset()
                services._native_handoff_hold_all = False
                message = '元の保存先に保存待ちを戻しました。一時停止中です。ジョブ一覧から再開できます。'
                binding.set_profile_notice(message, tone='positive')
                self._reload_shells(services)
                return True, message

    async def save_folder(self, persist, *, destination, on_wait=None):
        """Publish the selected path while preserving the old accepted work."""
        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed'
            if self._folder_switch_task is not None and not self._folder_switch_task.done():
                return 'jobs_busy'
            previous = self.current_services()
            engine = getattr(previous, 'batch_runs', None)
            can_switch = (getattr(previous, '_native_save_lease', None) is not None
                          and getattr(previous, 'managed_downloads', None) is not None and destination is not None)
            if can_switch and previous._download_busy():
                return await self._switch_save_generation(previous, destination, persist)
            reserve = engine.reserve_idle_for_profile() if engine is not None else nullcontext(True)
            with self._folder_switch_lease(ExitStack()) as reservation:
                if not reservation.enter_context(reserve):
                    if can_switch:
                        return await self._switch_save_generation(previous, destination, persist)
                    return 'jobs_busy'
                active = None
                queued = ()
                if previous.jobs is not None and not previous.closed:
                    tray = previous.tray
                    if tray is None:
                        return 'jobs_busy'
                    owners, active, queued = tray.hold_jobs_for_folder_switch(queued_owner=previous.static_jobs)
                    if not owners or (can_switch and (active is not None or queued)):
                        if owners:
                            tray.release_idle_jobs(owners)
                        if can_switch and previous._download_busy():
                            reservation.close()
                            return await self._switch_save_generation(previous, destination, persist)
                        return 'jobs_busy'
                    reservation.callback(self._release_folder_jobs, tray, owners)
                try:
                    original = self.binding.store.snapshot()
                except NativeProfileError:
                    return 'conflict'
                if original.queued_save_handoff is not None or original.save_drain is not None:
                    return 'jobs_busy'
                # Base profile + target verification must precede the CAS.
                # Killing the process between intent and CAS still leaves the
                # original settings; an unsafe target can never persist.
                from .managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped
                try:
                    await asyncio.to_thread(self._preflight_save_folder, original, destination)
                except NativeProfileConflict:
                    return 'conflict'
                except ManagedNetworkStopped:
                    return 'folder_stopped'
                except ManagedNetworkGateStorageError:
                    return 'folder_storage'
                except NativeSaveDestinationHeld:
                    return 'folder_held'
                except Exception as error:
                    return _folder_rejection(error) or 'folder_failed'
                if self._stopping or self.binding._closed:
                    return 'closed'
                writer_args = {}
                handoff = None
                if queued:
                    if original.save_parent is None or destination is None or original.cookie_file is None:
                        return 'jobs_busy'
                    status = self.binding.auth_status.status
                    if not status.ok or not status.user_id:
                        return 'jobs_busy'
                    from . import native_queue_handoff as queue_plan
                    try:
                        rows, records = await asyncio.to_thread(previous.capture_native_folder_queue, queued)
                        token = await asyncio.to_thread(queue_plan.create, self.binding.store.root,
                            original.save_parent, destination, rows, records, status.user_id)
                    except Exception:
                        return 'jobs_busy'
                    handoff = (token, rows, records, status.user_id)
                    writer_args['queued_save_handoff'] = token
                if active is not None:
                    if not queued:
                        ready = tray.folder_switch_ready(owners)
                        if ready is None:
                            return 'jobs_busy'
                        if ready:
                            active = None
                    if active is not None:
                        if original.save_parent is None or original.save_parent == destination:
                            return 'jobs_busy'
                        _owner, job = active
                        writer_args['previous_save_writer'] = NativeSaveWriter(
                            original.save_parent, job.job_id, job.attempt)
                if self._stopping or self.binding._closed:
                    return 'closed'
                snapshot = persist(**writer_args)
                if snapshot is None:
                    return 'save_failed'
                if handoff is not None:
                    sealed = False
                    try:
                        await asyncio.to_thread(previous.static_jobs.seal_forwarded_jobs, queued)
                        sealed = True
                        await asyncio.to_thread(queue_plan.mark, self.binding.store.root, token, 'sealed')
                    except Exception:
                        if self._stopping or self.binding._closed:
                            return 'closed'
                        source_restored = sealed and await self._restore_uninstalled_queue(previous, handoff)
                        return await self._rollback_pending_folder(
                            original, snapshot, previous, queued_restored=source_restored)
                if active is None and handoff is None:
                    return await self._apply(snapshot, previous, original=original, folder_selected=True)

                # The new selection is durable, and independent of the lifetime
                # of the previous job's input, output path and request context.
                # Final owner validation is performed before opening any new writer.
                self.binding.pending_save_snapshot = snapshot
                lease = reservation.pop_all()
                self._folder_switch_task = asyncio.create_task(self._finish_folder_switch(
                    previous, original, snapshot, tray, owners, lease, handoff=handoff))
                if on_wait is not None:
                    on_wait()
                return 'folder_pending'

    @staticmethod
    def _generation_queues(services):
        return {kind: queue for kind, queue in (
            ('image', services.static_jobs),
            ('novel', getattr(services.novel_jobs, 'jobs', None)),
            ('ugoira', getattr(services.ugoira, 'jobs', None)),
            ('extension', getattr(services.extension_commands, 'jobs', None)),
        ) if queue is not None}

    @staticmethod
    def _shared_save_sidecars(previous, values):
        from pathlib import Path

        result = {}
        recommendations = getattr(previous.recommendations, 'preferences', None)
        for name, store, root in (
            ('following_sync', previous.following_sync, values.get('following_sync_root')),
            ('recommendations', recommendations, values.get('recommendation_preferences_root')),
        ):
            if store is not None and root is not None and Path(root).exists() and Path(root).samefile(store.root):
                result[name] = store
        vault, vault_root = previous.external_vault, values.get('external_vault_root')
        if vault is not None and vault_root is not None and Path(vault_root).exists() and Path(vault_root).samefile(vault.root):
            result['external_vault'] = vault, previous.premium_authorization
        return result

    def _prepare_save_generation(self, original, candidate, previous):
        from .native_save_drain import SaveRootLease
        self._preflight_save_folder(original, candidate.save_parent)
        values = self._settings_for(candidate, expected=original)
        lease = SaveRootLease(candidate.save_parent, self.binding.managed_network_stop_scope)
        try:
            replacement, startups = self._replace(candidate, values, None, expected=original, lease=lease,
                                                   sidecars=self._shared_save_sidecars(previous, values))
            self._hold_readonly_save_parent(replacement, original.save_parent)
            return replacement, startups
        except BaseException:
            lease.close()
            raise

    async def _switch_save_generation(self, previous, destination, persist):
        """Prepare the new owner before atomically publishing its admission boundary."""
        from .bootstrap import _wire_followup
        from .job_service import UNFINISHED
        from .managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped
        from .native_save_drain import DrainAdmission, SaveDrain

        binding = self.binding
        replacement = None
        published = False
        try:
            original = binding.store.snapshot()
            if original.save_drain is not None or original.previous_save_writer is not None or original.queued_save_handoff is not None:
                return 'jobs_busy'
            if destination.samefile(original.save_parent):
                return 'unchanged'
            candidate = replace(original, save_parent=destination, revision=original.revision + 1,
                                save_generation=original.revision + 1,
                                previous_save_parents=previous_save_parents_after_change(original, destination))
            replacement, startups = await asyncio.to_thread(self._prepare_save_generation, original, candidate, previous)
            if self._stopping or binding._closed:
                return 'closed'
            await binding.drain_profile_checks()
            owners = self._generation_queues(previous)
            tray = previous.tray
            with ExitStack() as locks:
                if tray is not None:
                    locks.enter_context(tray._exit_lock)
                    if tray.closed or tray._native_closed:
                        return 'closed'
                locks.enter_context(previous._close_lock)
                engine = previous.batch_runs
                if engine is not None and not locks.enter_context(engine.reserve_idle_for_profile(allow_active=True)):
                    return 'jobs_busy'
                locks.enter_context(previous._media_admission_lock)
                for owner in sorted(owners.values(), key=id):
                    locks.enter_context(owner._condition)
                if self._stopping or binding._closed:
                    return 'closed'
                if any(owner._closing or owner._closed or owner._fatal or owner._native_exit_freeze
                       for owner in owners.values()):
                    return 'jobs_busy'
                replacement._native_save_lease.check()
                binding.managed_network_stop_scope.require_allowed()
                witness = SaveDrain(original.save_parent, candidate.revision, previous._native_save_lease.identity,
                    tuple((kind, job.job_id, job.attempt) for kind, owner in owners.items()
                          for job in owner._jobs.values() if job.state in UNFINISHED),
                    engine.run_id if engine is not None and engine.active else None,
                    binding.auth_status.status.user_id if binding.auth_status.status.ok else None,
                    original.save_generation)
                admission = DrainAdmission(previous, binding.store, witness, owners)
                # Both generations already use the same coordinator. Do not
                # wait for a reader while holding the job conditions.
                coordinator = getattr(binding, '_cookie_expiry_coordinator', None)
                if coordinator is not None:
                    if not coordinator.lock.acquire(blocking=False):
                        return 'jobs_busy'
                    locks.callback(coordinator.lock.release)
                snapshot = persist(save_drain=witness.encode())
                if snapshot is None:
                    return 'save_failed'
                if coordinator is not None:
                    coordinator.advance_save_snapshot(original, snapshot)
                previous._save_drain_admission = admission
                previous._borrowed_save_sidecars.update(replacement._borrowed_save_sidecars)
                replacement._borrowed_save_sidecars.clear()
                for kind, owner in owners.items():
                    owner._native_drain = admission, kind
                if engine is not None:
                    locks.callback(engine.seal_profile_admission)
                binding.launch_snapshot = snapshot
                binding._auth_profile_revision = snapshot.revision
                binding._header_cookie_saved_not_applied = False
                binding._recovery_restart_required = False
                binding.startup_auth_task = None
                if tray is not None:
                    previous.tray = None
                    replacement.tray = tray
                    tray.rebind(replacement)
                replacement._draining_save_queues = tuple(owners.values())
                setattr(self.app.state, _APP_KEY, replacement)
                published = True
                self._folder_switch_task = asyncio.create_task(self._drain_save_generation(previous, replacement, witness))
            previous.retire_save_admissions()
            replacement._configure_request_preferences(previous=previous)
            if replacement.external_vault is not None and replacement.external_vault is previous.external_vault:
                replacement._configure_save_vault_preferences()
            else:
                replacement._start_save_generation_vault()
            _wire_followup(binding, replacement)
            if previous.extension_bridge is not None:
                await asyncio.to_thread(previous.extension_bridge.close)
                previous.extension_bridge = None
            for start in startups:
                start()
            self._restart_auth_after_reopen()
            binding.set_profile_notice(
                '保存先を変更しました。実行中のジョブは元の保存先へ完走します（既存作品は移動しません）',
                tone='positive')
            self._reload_shells(previous)
            return 'applied'
        except NativeProfileConflict:
            return 'applied' if published else 'conflict'
        except ManagedNetworkStopped:
            return 'applied' if published else 'folder_stopped'
        except ManagedNetworkGateStorageError:
            return 'applied' if published else 'folder_storage'
        except NativeSaveDestinationHeld:
            return 'applied' if published else 'folder_held'
        except Exception as error:
            if published:
                _warn_folder_failure(error)
                binding.set_profile_notice('保存先の復旧を確認できません。設定を再読込してください。', tone='warning')
                self._reload_shells(previous)
                return 'applied'
            return _folder_rejection(error) or 'folder_failed'
        finally:
            if replacement is not None and not published:
                await replacement.drain_startup_discovery()
                await asyncio.to_thread(replacement.close)

    def _prepare_save_recovery(self, snapshot, witness, current):
        from .native_save_drain import SaveRootLease, recovery_queue_records

        lease = SaveRootLease(witness.parent, self.binding.managed_network_stop_scope, existing=True)
        try:
            queued, uncertain = recovery_queue_records(lease, witness)
            source = replace(snapshot, save_parent=witness.parent, previous_save_parents=(),
                             queued_save_handoff=None, save_drain=None, save_generation=witness.origin_generation)
            values = self._settings_for(source, expected=snapshot)
            previous, _ = self._replace(source, values, None, expected=snapshot, lease=lease,
                                        recovery=queued, sidecars=self._shared_save_sidecars(current, values))
            return previous, uncertain
        except BaseException:
            lease.close()
            raise

    async def _recover_save_generation(self):
        from .account_scope import require_same_account
        from .job_service import UNFINISHED
        from .managed_network_stop_gate import ManagedNetworkStopped, ManagedNetworkGateStorageError
        from .native_save_drain import DrainAdmission, SaveDrainError

        binding = self.binding
        previous = None
        handed_off = False
        witness = None
        try:
            current = self.current_services()
            snapshot, witness = binding.store.read_save_drain()
            previous, uncertain = await asyncio.to_thread(self._prepare_save_recovery, snapshot, witness, current)
            if self._stopping or binding._closed:
                return
            owners = self._generation_queues(previous)
            engine = previous.enable_batch_runs() if witness.batch is not None else None
            admission = DrainAdmission(previous, binding.store, witness, owners)
            previous._save_drain_admission = admission
            previous.retire_save_admissions()
            for kind, owner in owners.items():
                owner._native_drain = admission, kind
            uncertain = {(kind, job_id) for kind, job_id in uncertain
                         if kind not in owners or (job := owners[kind].retained_job(job_id)) is None
                         or job.state != 'done'}
            uncertain.update((kind, job_id) for kind, job_id, _ in witness.jobs if kind not in owners)
            run = engine.ledger.run(witness.batch) if engine is not None else None
            batch_unresolved = engine is not None and run is None
            unfinished = any(job.state in UNFINISHED for owner in owners.values() for job in owner.snapshot())
            resume_batch = run is not None and run.state == 'interrupted' and not uncertain
            if unfinished or resume_batch:
                if witness.account is None or previous.live_client is None:
                    raise SaveDrainError('旧保存先のアカウントを確認できません。')
                binding.managed_network_stop_scope.require_allowed()
                require_same_account(witness.account, await asyncio.to_thread(previous.live_client.verify_identity))
                if self._stopping or binding._closed:
                    return
                for owner in owners.values():
                    owner.start_forwarded_jobs()
            if resume_batch:
                for owner in owners.values():
                    while not owner.faulted and any(job.state in {'queued', 'running'} for job in owner.snapshot()):
                        if self._stopping or binding._closed:
                            return
                        await asyncio.sleep(.1)
                if any(owner.faulted for owner in owners.values()):
                    batch_unresolved = True
                else:
                    try:
                        await asyncio.to_thread(engine.restore_save_drain, run)
                    except (RuntimeError, ValueError):
                        batch_unresolved = True
            elif run is not None and run.state == 'interrupted':
                batch_unresolved = True
            handed_off = True
            current._draining_save_queues = tuple(owners.values())
            await self._drain_save_generation(previous, current, witness, uncertain=uncertain,
                                              batch_unresolved=batch_unresolved)
        except (ManagedNetworkStopped, ManagedNetworkGateStorageError):
            binding.set_profile_notice('取得停止のため旧保存先の引継ぎを保留しています。', tone='warning')
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            if previous is not None and not handed_off:
                await previous.drain_startup_discovery()
                await asyncio.to_thread(previous.close)
                previous = None
            if witness is not None and not handed_off and not self._stopping and not binding._closed:
                try:
                    async with self._transition:
                        self._settle_save_drain(current, snapshot, witness, isolate=True)
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    binding.set_profile_notice('旧保存先の引継ぎ記録を確認できません。', tone='warning')
                else:
                    self._announce_isolated_save_drain()
                    await current.refresh_library_snapshot()
            else:
                binding.set_profile_notice('旧保存先の引継ぎ記録を確認できません。', tone='warning')
        finally:
            if previous is not None and not handed_off:
                await previous.drain_startup_discovery()
                await asyncio.to_thread(previous.close)

    async def _drain_save_generation(self, previous, replacement, witness, *, uncertain=(), batch_unresolved=False):
        from .job_service import UNFINISHED
        try:
            owners = self._generation_queues(previous)
            engine = previous.batch_runs
            while not self._stopping and not self.binding._closed:
                if any(owner.faulted for owner in owners.values()):
                    break
                if (not (engine is not None and engine.active)
                        and all(owner._active is None and not any(job.state in UNFINISHED for job in owner.snapshot())
                                for owner in owners.values())):
                    break
                await asyncio.sleep(.1)
            await previous.drain_startup_discovery()
            # Disable all producers and join the workers before the history is
            # finalized. Hold the root lease through the profile commit.
            lease, previous._native_save_lease = previous._native_save_lease, None
            try:
                await asyncio.to_thread(previous.close)
                if self._stopping or self.binding._closed:
                    return
                async with self._transition:
                    selected, active = self.binding.store.read_save_drain()
                    if replace(active, jobs=()) != replace(witness, jobs=()):
                        raise NativeProfileConflict('旧保存先の引継ぎ記録が変わりました。')
                    damaged = any(owner.faulted for owner in owners.values())
                    jobs = []
                    if not damaged:
                        for kind, job_id, attempt in active.jobs:
                            job = owners[kind].retained_job(job_id) if kind in owners else None
                            if (job is None or job.attempt != attempt or job.state in UNFINISHED
                                    or job.error_code == 'interrupted'
                                    or ((kind, job_id) in uncertain and job.state != 'done')):
                                jobs.append((kind, job_id, attempt))
                    isolate = bool(damaged or jobs or batch_unresolved)
                    self._settle_save_drain(replacement, selected, active, isolate=isolate,
                        jobs=None if damaged else jobs, keep_batch=damaged or batch_unresolved)
                    if isolate:
                        self._announce_isolated_save_drain()
            finally:
                if previous.closed:
                    lease.close()
                    replacement._draining_save_queues = ()
                else:
                    previous._native_save_lease = lease
            if not replacement.closing:
                await replacement.refresh_library_snapshot()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            self.binding.set_profile_notice('保存先の復旧を確認できません。元の保存先の状態を確認してください。', tone='warning')

    @staticmethod
    def _hold_readonly_save_parent(services, parent):
        history = getattr(services, '_native_saved_artworks', None)
        if history is not None:
            history.set_draining_parent(parent)

    def _settle_save_drain(self, services, selected, witness, *, isolate, jobs=None, keep_batch=True):
        binding = self.binding
        coordinator = getattr(binding, '_cookie_expiry_coordinator', None)
        with coordinator.lock if coordinator is not None else nullcontext():
            if isolate:
                settled = binding.store.isolate_save_drain(witness, jobs=jobs, keep_batch=keep_batch)
            else:
                settled = binding.store.finish_save_drain(witness.generation)
            if coordinator is not None:
                coordinator.advance_save_snapshot(selected, settled)
        # A concurrent settings revision may belong to a different writer.
        # Only the handoff field was applied to this running generation.
        if binding.launch_snapshot.save_drain == selected.save_drain:
            binding.launch_snapshot = replace(binding.launch_snapshot, save_drain=None)
        self._hold_readonly_save_parent(services, None)
        self._retained_folder_settings(services, settled)

    def _announce_isolated_save_drain(self):
        self.binding.set_profile_notice(
            '結果を確認できない旧保存先のジョブを保留しました。該当ジョブは自動では再実行しません。', tone='warning')

    async def decide_isolated_save_drain(self, generation, expected_revision, *, retry):
        from .native_save_drain import SaveRootLease, recovery_queue_records

        async with self._transition:
            binding = self.binding
            services = self.current_services()
            startup = getattr(services, 'media_startup', None)
            if (self._stopping or binding._closed or self._folder_change_pending()
                    or (startup is not None and startup.settings_generation(services) is None)):
                return '保存先の確認中は旧ジョブの保留を変更できません。'
            try:
                witness = next((item for item in binding.store.isolated_save_drains()
                                if item.generation == generation), None)
                if witness is None or binding.store.snapshot().revision != expected_revision:
                    return '保留状態が変わりました。設定を開き直してください。'
                if retry:
                    def confirm_source():
                        lease = SaveRootLease(witness.parent, binding.managed_network_stop_scope, existing=True)
                        try:
                            recovery_queue_records(lease, witness)
                        finally:
                            lease.close()

                    await asyncio.to_thread(confirm_source)
                    if self._stopping or binding._closed:
                        return '旧保存先の確認を終了しました。'
                binding.store.decide_isolated_save_drain(witness, expected_revision=expected_revision,
                    decision='manual-retry' if retry else 'discard')
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return '旧保存先または受付記録を確認できません。保留を維持しました。'
            if retry:
                return '旧保存先を選択した後、キューでジョブを確認して手動で再試行できます。'
            return '旧保存先の引継ぎを破棄しました。作品とジョブ履歴は元の場所にあります。'

    @staticmethod
    def _retained_folder_settings(services, snapshot):
        from nicegui import Client

        for client in tuple(Client.instances.values()):
            shell = getattr(client, 'pixivvault_shell', None)
            if shell is None or shell.services is not services or shell.closed:
                continue
            view = shell.profile_view
            if view is not None and view.snapshot is not None and view.snapshot.revision == snapshot.revision:
                view._set_snapshot(snapshot)

    async def _rollback_pending_folder(self, original, snapshot, previous, *, queued_restored=False):
        if self._stopping or self.binding._closed:
            return 'closed'
        try:
            return await self._restore_folder(
                original, snapshot, previous, 'failed', queued_restored=queued_restored)
        except Exception:
            return 'folder_restore_failed'

    async def _restore_uninstalled_queue(self, previous, handoff):
        if handoff is None:
            return True
        if self._stopping or self.binding._closed or previous.closed or previous.closing:
            return False
        try:
            await asyncio.to_thread(previous.static_jobs.unseal_forwarded_jobs, handoff[1])
        except Exception:
            return False
        return True

    async def _clear_exact_queue_rollback(self, original, token, previous):
        # Only a successful in-place unseal can remove the rollback fence.
        binding = self.binding
        try:
            current = binding.store.snapshot()
            if (current.save_parent != original.save_parent or current.queued_save_handoff != token
                    or binding.launch_snapshot != current):
                return
            restored = await asyncio.to_thread(binding.store.update,
                expected_revision=current.revision, queued_save_handoff=original.queued_save_handoff)
        except Exception:
            return
        binding.launch_snapshot = restored
        binding._auth_profile_revision = restored.revision
        previous._native_handoff_targets = frozenset()

    async def _publish_folder_queue(self, original, selected, handoff):
        from . import native_queue_handoff as queue_plan

        binding = self.binding
        token, rows, records, account = handoff
        try:
            services = self.current_services()
            tasks = [binding.startup_auth_task, getattr(services.media_startup, 'task', None)]
            if tasks[0] is None:
                raise NativeProfileError('destination authentication unconfirmed')
            await asyncio.wait_for(asyncio.gather(
                *(asyncio.shield(task) for task in tasks if task is not None)), timeout=12)
            status = binding.auth_status.status
            if (self._stopping or binding._closed or not status.ok or status.user_id != account
                    or binding.store.snapshot() != selected or selected.cookie_file != original.cookie_file
                    or selected.queued_save_handoff != token):
                raise NativeProfileError('destination authentication context changed')
            await asyncio.to_thread(queue_plan.verify, binding.store.root, token, original.save_parent,
                                    selected.save_parent, rows, records, account)
            # A concurrent, already-admitted guarded GET can temporarily hold
            # the existing gate lock. Retry only this local admission check;
            # a persisted STOP or different authority is never retried.
            from .job_service import JobAdmissionDeferred
            deadline = asyncio.get_running_loop().time() + 5
            while True:
                try:
                    await asyncio.to_thread(services.install_native_folder_queue, rows, records,
                        on_installed=lambda: queue_plan.mark(binding.store.root, token, 'installed'))
                    break
                except JobAdmissionDeferred:
                    if (self._stopping or binding.store.snapshot() != selected
                            or binding.auth_status.status.user_id != account):
                        raise NativeProfileError('destination authentication context changed') from None
                    if asyncio.get_running_loop().time() >= deadline:
                        raise
                    await asyncio.sleep(.1)
            settled = await asyncio.to_thread(binding.store.update, expected_revision=selected.revision,
                                               queued_save_handoff=None)
        except Exception:
            binding.set_profile_notice(
                '一部の保存待ちを引き継げませんでした。同じ作品を自動で再実行しません。', tone='warning')
            self._reload_shells(self.current_services())
            return False
        binding.launch_snapshot = settled
        binding._auth_profile_revision = settled.revision
        self._reload_shells(self.current_services())
        return True

    async def _finish_folder_switch(self, previous, original, snapshot, tray, owners, lease, *, handoff):
        """Drain but never cancel the previously admitted item on path change."""
        binding = self.binding
        with self._folder_switch_lease(lease):
            try:
                while not self._stopping and not binding._closed:
                    ready = tray.folder_switch_ready(owners)
                    if ready is not False:
                        break
                    await asyncio.sleep(.1)
                async with self._transition:
                    binding.pending_save_snapshot = None
                    if self._stopping or binding._closed:
                        # Shutdown owns the frozen old queues. Leave the durable
                        # writer/handoff in place for the next startup to inspect.
                        return
                    if tray.folder_switch_ready(owners) is True:
                        # Once the original job is durably terminal, the handoff
                        # record can be cleared in the next owned CAS. A crash
                        # before this point leaves exact old job attribution.
                        try:
                            settled = await asyncio.to_thread(binding.store.update,
                                expected_revision=snapshot.revision, previous_save_writer=None)
                        except NativeProfileConflict:
                            result = 'conflict'
                        except Exception:
                            source_restored = await self._restore_uninstalled_queue(previous, handoff)
                            result = await self._rollback_pending_folder(
                                original, snapshot, previous, queued_restored=source_restored)
                        else:
                            if self._stopping or binding._closed:
                                return
                            result = await self._apply(settled, previous, original=original, folder_selected=True)
                            if handoff is not None and not self._stopping and not binding._closed:
                                if result == 'applied':
                                    await self._publish_folder_queue(original, settled, handoff)
                                elif await self._restore_uninstalled_queue(previous, handoff):
                                    await self._clear_exact_queue_rollback(original, handoff[0], previous)
                        if result not in ('applied', 'unchanged') and not previous.closed:
                            message = ('別の画面で変更された設定を再読込しました。' if result == 'conflict'
                                       else folder_error_message(result))
                            binding.set_profile_notice(message, tone='warning')
                            self._reload_shells(previous)
                        return
                    # A manual pause or an unconfirmed terminal commit must
                    # release the freeze and keep original job ownership.
                    # CAS cannot overwrite a later edit by another actor.
                    source_restored = await self._restore_uninstalled_queue(previous, handoff)
                    rollback = await self._rollback_pending_folder(
                        original, snapshot, previous, queued_restored=source_restored)
                    if not self._stopping and not binding._closed:
                        message = FOLDER_ERRORS.get(rollback, JOBS_BUSY)
                        binding.set_profile_notice(message, tone='warning')
                        self._reload_shells(previous)
            finally:
                binding.pending_save_snapshot = None

    async def save(self, persist):
        """Reserve the running queues before persisting a changed profile."""
        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed'
            if self._folder_change_pending():
                return 'jobs_busy'
            previous = self.current_services()
            with self._hold_idle_jobs(previous) as idle:
                if not idle:
                    return 'jobs_busy'
                try:
                    original = self.binding.store.snapshot()
                except NativeProfileError:
                    return 'conflict'
                snapshot = persist()
                if snapshot is None:
                    return 'save_failed'
                return await self._apply(snapshot, previous, original=original)

    def _persist_cookie(self, cookie, snapshot, **changes):
        from .native_startup import _application_folder
        from .pixiv_read_client import _read_cookies
        from .test_owner_runtime import require_inside

        require_inside(cookie)
        _existing(cookie, kind='file')
        jar, _ = _read_cookies(cookie)
        if changes.get('save_parent', snapshot.save_parent) is None:
            fallback = default_save_parent(self.binding.store.root)
            parent = self.binding.default_parent or fallback
            require_inside(parent)
            _assert_chain(parent)
            try:
                parent.mkdir(exist_ok=True)
            except PermissionError:
                if parent == fallback:
                    raise
                parent = fallback
                require_inside(parent)
                _assert_chain(parent)
                parent.mkdir(exist_ok=True)
            changes['save_parent'] = parent
        parent = changes.get('save_parent', snapshot.save_parent)
        if cookie.parent == _application_folder() and parent == cookie.parent / 'Images':
            # A file beside the exe cannot be a permanent read-only source:
            # Images is below that same directory. Adopt just the selected
            # Pixiv entries in the existing owned store, in one profile CAS.
            if self.binding.cookie_store_factory is None:
                raise ValueError('Cookieの専用保管先が利用できません。')
            store = self.binding._open_cookie_store()
            candidate = store.prepare_selected(jar, expected_revision=snapshot.revision)
            result = store.commit(candidate, save_parent=parent)
            saved = self.binding.store.snapshot()
            if saved.revision != result.profile_revision:
                raise NativeProfileConflict('別の画面で設定が変更されました。')
            return saved
        if 'save_parent' in changes:
            changes['previous_save_parents'] = previous_save_parents_after_change(snapshot, parent)
        return self.binding.store.update(
            cookie_file=cookie, expected_revision=snapshot.revision, **changes)

    async def import_cookie(self, cookie, snapshot, *, on_saved, **changes):
        from .extension_cookie_store import CookieSyncCommitUnconfirmed, CookieSyncConflict, CookieSyncError
        # A pending folder selection takes precedence over the default.
        from .pixiv_read_client import CookieSourceRejected

        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed'
            if self._folder_change_pending():
                return 'jobs_busy'
            previous = self.current_services()
            with self._hold_idle_jobs(previous) as idle:
                if not idle:
                    return 'jobs_busy'
                try:
                    saved = await asyncio.to_thread(self._persist_cookie, cookie, snapshot, **changes)
                except CookieSourceRejected:
                    return 'cookie_rejected'
                except (NativeProfileConflict, CookieSyncConflict):
                    return 'conflict'
                except CookieSyncCommitUnconfirmed:
                    return 'commit_unconfirmed'
                except (OSError, ValueError, CookieSyncError):
                    return 'selection_failed'
                self.binding._header_cookie_saved_not_applied = True
                on_saved(saved)
                return await self._apply(saved, previous, original=snapshot, imported=True)

    async def apply(self, snapshot):
        """Apply a revision already committed by the authentication flow."""
        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed'
            if self._folder_change_pending():
                return 'jobs_busy'
            previous = self.current_services()
            with self._hold_idle_jobs(previous) as idle:
                if not idle:
                    return 'jobs_busy'
                return await self._apply(snapshot, previous)

    def _preflight_storage_move(self, current, new_parent):
        from pathlib import Path
        from .managed_network_stop_storage_binding import _expected, _verify
        from .managed_stop_migration_binding import verified_storage
        from .native_profile import _check_config
        from .native_storage_move import (
            StorageMoveDestinationExistsError, StorageMoveError,
            StorageMoveInsufficientSpaceError, StorageMoveOwnershipError,
            format_bytes, inspect_storage_move,
        )

        binding = self.binding
        if current.save_parent is None:
            raise StorageMoveError('元の保存先が設定されていません。')
        dest = Path(new_parent)
        candidate = replace(current, save_parent=dest)
        try:
            if dest != current.save_parent:
                validate_new_save_parent_length(dest)
            _check_config(candidate, binding.store.root, live_paths=True)
            values = binding.store.native_kwargs(candidate)
            validate_profile_boundaries(binding.store.root, candidate, values)
        except NativeProfileError as exc:
            raise StorageMoveError(str(exc)) from None
        except (OSError, ValueError):
            raise StorageMoveError('移動先のパスが設定境界に適合しません。') from None

        summary = inspect_storage_move(
            current.save_parent, dest, profile_root=binding.store.root,
        )
        if summary.destination_exists:
            raise StorageMoveDestinationExistsError(
                '移動先にすでに PixivVault-NiceGUI フォルダが存在するため、上書きを防いで中止しました。別のフォルダを選んでください。'
            )
        if summary.free_bytes < summary.required_bytes:
            raise StorageMoveInsufficientSpaceError(
                f'移動先の空き容量が不足しています（必要: {format_bytes(summary.required_bytes)} / 空き: {format_bytes(summary.free_bytes)}）。'
            )
        scope = binding.managed_network_stop_scope
        owner_binding_bytes = None
        if scope is not None:
            owner_binding_bytes = _expected(scope)
            if not (_verify(summary.source_base, owner_binding_bytes)
                    or verified_storage(scope, summary.source_base)):
                raise StorageMoveOwnershipError('元の保存先の所有情報を確認できません。')
        return summary, owner_binding_bytes

    async def _reopen_services(self, snapshot, previous, values=None):
        binding = self.binding
        if values is None:
            values = await asyncio.to_thread(self._settings_for, snapshot)
        replacement, startups = await asyncio.to_thread(self._replace, snapshot, values, previous)
        tray = previous.tray
        try:
            if tray is not None:
                tray.rebind(replacement)
                replacement.tray = tray
            for start in startups:
                start()
        except Exception:
            await replacement.drain_startup_discovery()
            await asyncio.to_thread(replacement.close)
            raise
        setattr(self.app.state, _APP_KEY, replacement)
        binding._auth_profile_revision = snapshot.revision
        binding._recovery_restart_required = False
        binding._header_cookie_saved_not_applied = False
        binding.startup_auth_task = None
        return replacement

    def _restart_auth_after_reopen(self, *, imported=False):
        from .auth_status import CHECKING

        binding = self.binding
        binding.auth_status.publish(CHECKING)
        binding.start_startup_auth_check(startup=False, imported=imported)

    async def move_storage(self, new_parent, expected_revision, *,
                           on_saved=None, on_progress=None, cancel_event=None):
        """Copy+verify existing storage to new_parent, then switch settings and reload."""
        from pathlib import Path
        from .native_storage_move import (
            MOVE_KEEP_ORIGINAL_NOTICE,
            StorageMoveCancelledError, StorageMoveDestinationExistsError,
            StorageMoveError, StorageMoveInsufficientSpaceError,
            StorageMoveOwnershipError, StorageMoveVerificationError,
            copy_and_verify_storage,
        )

        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed', '終了処理中のため移動できません。'
            if self._folder_change_pending():
                return 'jobs_busy', JOBS_BUSY
            binding = self.binding
            previous = self.current_services()
            with self._hold_idle_jobs(previous) as idle:
                if not idle:
                    return 'jobs_busy', JOBS_BUSY
                try:
                    current = binding.store.snapshot()
                except Exception:
                    return 'move_failed', '現在の保存先設定を読み込めませんでした。'
                if current.revision != expected_revision:
                    return 'conflict', '別の画面で設定が変わりました。入力を確認して再読込してください。'
                dest = Path(new_parent)
                try:
                    _summary, owner_binding_bytes = await asyncio.to_thread(
                        self._preflight_storage_move, current, dest,
                    )
                except StorageMoveInsufficientSpaceError as exc:
                    return 'insufficient_space', str(exc)
                except StorageMoveDestinationExistsError as exc:
                    return 'destination_exists', str(exc)
                except StorageMoveOwnershipError as exc:
                    return 'ownership_failed', str(exc)
                except StorageMoveError as exc:
                    return 'move_failed', str(exc)
                except Exception:
                    return 'move_failed', '移動前の確認に失敗しました。元の保存先の設定のままです。'

                binding._applying_profile = True
                closed_previous = False
                try:
                    if not previous.closed:
                        await previous.drain_startup_discovery()
                    await binding.drain_profile_checks()
                    if not previous.closed:
                        await asyncio.to_thread(previous.close)
                    closed_previous = True
                    binding.reset_profile_reader()

                    await asyncio.to_thread(
                        copy_and_verify_storage,
                        current.save_parent,
                        dest,
                        profile_root=binding.store.root,
                        owner_binding_bytes=owner_binding_bytes,
                        on_progress=on_progress,
                        cancel_event=cancel_event,
                    )
                except StorageMoveInsufficientSpaceError as exc:
                    failure = ('insufficient_space', str(exc))
                except StorageMoveCancelledError as exc:
                    failure = ('cancelled', str(exc))
                except StorageMoveVerificationError as exc:
                    failure = ('verify_failed', str(exc))
                except StorageMoveDestinationExistsError as exc:
                    failure = ('destination_exists', str(exc))
                except StorageMoveOwnershipError as exc:
                    failure = ('ownership_failed', str(exc))
                except StorageMoveError as exc:
                    failure = ('move_failed', str(exc))
                except Exception:
                    failure = ('move_failed', 'データのコピー中にエラーが発生しました。元の保存先の設定のままです。')
                else:
                    failure = None

                if failure is not None:
                    try:
                        if closed_previous:
                            await self._reopen_services(current, previous)
                    finally:
                        binding._applying_profile = False
                    if closed_previous:
                        self._restart_auth_after_reopen()
                        binding.set_profile_notice(failure[1], tone='warning')
                        self._reload_shells(previous)
                    return failure

                # Verified complete copy is now published at dest / PixivVault-NiceGUI.
                # Switch save_parent in the profile store.
                try:
                    saved = await asyncio.to_thread(
                        binding.store.update,
                        save_parent=dest,
                        # Verified copy only covers owned managed/ledger outputs.
                        # Keep archive-only originals readable, with the new
                        # owner winning dedup for copies present in both.
                        previous_save_parents=previous_save_parents_after_change(current, dest),
                        expected_revision=expected_revision,
                    )
                except NativeProfileConflict:
                    restore_target = current
                    try:
                        restore_target = binding.store.snapshot()
                    except Exception:
                        pass
                    try:
                        await self._reopen_services(restore_target, previous)
                    finally:
                        binding._applying_profile = False
                    self._restart_auth_after_reopen()
                    message = '別の画面で設定が変わりました。元の保存先の設定のままです。'
                    binding.set_profile_notice(message, tone='warning')
                    self._reload_shells(previous)
                    return 'conflict', message
                except Exception:
                    try:
                        await self._reopen_services(current, previous)
                    finally:
                        binding._applying_profile = False
                    self._restart_auth_after_reopen()
                    message = '設定を保存できませんでした。元の保存先の設定のままです。'
                    binding.set_profile_notice(message, tone='warning')
                    self._reload_shells(previous)
                    return 'save_failed', message

                result = await self._apply(saved, previous, original=current, moved=True, on_saved=on_saved)
                if result == 'applied':
                    return result, MOVE_KEEP_ORIGINAL_NOTICE
                if result == 'conflict':
                    return result, '別の画面で設定が変わりました。再読込してください。'
                return 'move_failed', folder_error_message(result)

    async def _restore_folder(self, original, saved, previous, failure, *, queued_restored=False):
        """Undo our own selection; keep unresolved source/destination authority visible."""
        binding = self.binding
        if failure != 'conflict':
            try:
                restored = await asyncio.to_thread(
                    binding.store.update, expected_revision=saved.revision,
                    save_parent=original.save_parent, cookie_file=original.cookie_file,
                    previous_save_parents=original.previous_save_parents,
                    previous_save_writer=original.previous_save_writer,
                    _restore_save_generation=original.save_generation,
                    queued_save_handoff=(saved.queued_save_handoff if
                                         saved.queued_save_handoff is not None and not queued_restored
                                         else original.queued_save_handoff),
                    similarity_model_file=original.similarity_model_file,
                    similarity_provider=original.similarity_provider, similarity_auto=original.similarity_auto,
                )
            except NativeProfileConflict:
                failure = 'conflict'
            else:
                failure = 'folder_' + failure
        if previous.closed:
            if failure == 'conflict':
                restored = binding.store.snapshot()
            binding.reset_profile_reader()
            await self._reopen_services(restored, previous)
        elif failure != 'conflict':
            binding.launch_snapshot = restored
            binding._auth_profile_revision = restored.revision
            if restored.queued_save_handoff is not None:
                from .native_queue_handoff import gate_state
                previous._native_handoff_targets, previous._native_handoff_hold_all = gate_state(
                    binding.store.root, restored.queued_save_handoff, restored.save_parent)
            if previous.closing:
                raise RuntimeError('previous services still closing')
        return failure

    async def _apply(self, snapshot, previous, *, original=None, imported=False, moved=False,
                     folder_selected=False, on_saved=None):
        from .pixiv_read_client import CookieSourceRejected
        from .managed_network_stop_gate import ManagedNetworkGateStorageError
        from .native_storage_move import MOVE_KEEP_ORIGINAL_NOTICE

        binding = self.binding
        original = original or binding.launch_snapshot
        changing_folder = snapshot.save_parent != original.save_parent
        if snapshot == binding.launch_snapshot and not previous.closing:
            binding._header_cookie_saved_not_applied = False
            binding.request_cookie_check()
            return 'unchanged'

        binding._applying_profile = True
        rejection = None
        try:
            try:
                values = await asyncio.to_thread(self._settings_for, snapshot)
                # Drain readers before closing their stores. A verified move
                # already did this before copying the source.
                if not previous.closed:
                    await previous.drain_startup_discovery()
                    await binding.drain_profile_checks()
                    await asyncio.to_thread(previous.close)
                    binding.reset_profile_reader()
                await self._reopen_services(snapshot, previous, values)
            except CookieSourceRejected:
                failure = 'cookie'
            except NativeProfileConflict:
                failure = 'conflict'
            except ManagedNetworkGateStorageError:
                failure = 'storage'
            except Exception as error:
                if changing_folder:
                    rejection = _folder_rejection(error)
                failure = 'failed'
            else:
                failure = None

            if failure:
                if not changing_folder:
                    return failure
                try:
                    failure = await self._restore_folder(original, snapshot, previous, failure)
                except Exception as error:
                    _warn_folder_failure(error)
                    return 'folder_restore_failed'
                if failure == 'folder_failed' and rejection is not None:
                    failure = rejection
                if not previous.closed:
                    return failure
        finally:
            binding._applying_profile = False

        if failure == 'conflict':
            binding.set_profile_notice('別の画面で変更された設定を再読込しました。', tone='warning')
        elif failure:
            binding.set_profile_notice(folder_error_message(failure), tone='warning')
        elif moved:
            if on_saved is not None:
                on_saved(snapshot)
            binding.set_profile_notice(MOVE_KEEP_ORIGINAL_NOTICE, tone='positive')
        elif folder_selected and changing_folder and snapshot.save_parent is not None:
            binding.set_profile_notice(
                '保存先を変更しました。実行中のジョブは元の保存先へ完走します（既存作品は移動しません）',
                tone='positive')
        self._restart_auth_after_reopen(imported=imported and not failure)
        self._reload_shells(previous)
        return failure or 'applied'

    @staticmethod
    def _reload_shells(previous):
        from nicegui import Client, ui

        for client in tuple(Client.instances.values()):
            shell = getattr(client, 'pixivvault_shell', None)
            if shell is not None and shell.services is previous and not shell.closed:
                with client:
                    page = getattr(client, 'pixivvault_profile_page', None)
                    if page is not None and shell.refresh_open_settings(page):
                        continue
                    ui.navigate.reload()
                    shell.close()

    async def shutdown(self):
        self._stopping = True
        pending = self._folder_switch_task
        if pending is not None and not pending.done():
            await asyncio.shield(pending)
        self.current_services().begin_vault_shutdown()
        async with self._transition:
            services = self.current_services()
            services.begin_vault_shutdown()
            services._asgi_shutdown_started = True
            self.binding._applying_profile = True
            try:
                await services.drain_startup_discovery()
                await self.binding.drain_profile_checks()
            finally:
                try:
                    if not services.closed:
                        await asyncio.to_thread(services.close)
                finally:
                    if services.closed:
                        try:
                            self._folder_shutdown_cleanup.close()
                        finally:
                            self.binding.close()
