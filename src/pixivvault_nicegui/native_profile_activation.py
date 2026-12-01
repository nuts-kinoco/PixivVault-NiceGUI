"""Apply a saved first-use profile in the existing application and window."""

import asyncio
from contextlib import contextmanager

from .managed_network_stop_startup import retry_startup_lock, startup_lock_deadline
from .managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding,
)
from .native_profile import (
    NativeProfileConflict, ROOT_NAMES, _assert_chain, _existing,
    default_save_parent, provision_storage,
)
from .native_startup import validate_profile_boundaries
from .services import _APP_KEY


class NativeProfileActivation:
    def __init__(self, app, binding, options):
        self.app = app
        self.binding = binding
        self.options = options
        self._transition = asyncio.Lock()
        self._stopping = False

    def current_services(self):
        return getattr(self.app.state, _APP_KEY)

    def media_catalog(self):
        return self.current_services().images

    async def build_page(self):
        from nicegui import ui
        from .ui.shell import build_demo_page

        async with self._transition:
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

    def _settings_for(self, snapshot):
        from .pixiv_read_client import _read_cookies

        binding = self.binding
        scope = binding.managed_network_stop_scope
        shared = binding.shared_network_stop_scope
        deadline = startup_lock_deadline()
        with binding.store.pinned_snapshot() as current:
            if current != snapshot:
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

    def _replace(self, snapshot, values, previous):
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
            if current != snapshot:
                raise NativeProfileConflict('別の画面で設定が変更されました。')
            old_snapshot = binding.launch_snapshot
            binding.launch_snapshot = snapshot
            try:
                options.update(_runtime_startups=startups, _previous_services=previous)
                replacement = register_pages(**options)
            except BaseException:
                binding.launch_snapshot = old_snapshot
                raise
            setattr(self.app.state, _APP_KEY, replacement)
        return replacement, startups

    _profile_options = (
        'pixiv_cookie_file', 'library_readonly_db', 'library_image_root',
        'novel_download_root',
        'similarity_model_file', 'similarity_provider', 'similarity_auto',
    )

    @contextmanager
    def _hold_idle_jobs(self, services):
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

    async def save(self, persist):
        """Reserve the running queues before persisting a changed profile."""
        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed'
            previous = self.current_services()
            with self._hold_idle_jobs(previous) as idle:
                if not idle:
                    return 'jobs_busy'
                snapshot = persist()
                if snapshot is None:
                    return 'save_failed'
                return await self._apply(snapshot, previous)

    def _persist_cookie(self, cookie, snapshot, **changes):
        from .pixiv_read_client import _read_cookies
        from .test_owner_runtime import require_inside

        require_inside(cookie)
        _existing(cookie, kind='file')
        _read_cookies(cookie)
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
        return self.binding.store.update(
            cookie_file=cookie, expected_revision=snapshot.revision, **changes)

    async def import_cookie(self, cookie, snapshot, *, on_saved, **changes):
        # A pending folder selection takes precedence over the default.
        from .pixiv_read_client import CookieSourceRejected

        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed'
            previous = self.current_services()
            with self._hold_idle_jobs(previous) as idle:
                if not idle:
                    return 'jobs_busy'
                try:
                    saved = await asyncio.to_thread(self._persist_cookie, cookie, snapshot, **changes)
                except CookieSourceRejected:
                    return 'cookie_rejected'
                except NativeProfileConflict:
                    return 'conflict'
                except (OSError, ValueError):
                    return 'selection_failed'
                on_saved(saved)
                return await self._apply(saved, previous, imported=True)

    async def apply(self, snapshot):
        """Apply a revision already committed by the authentication flow."""
        async with self._transition:
            if self._stopping or self.binding._closed:
                return 'closed'
            previous = self.current_services()
            with self._hold_idle_jobs(previous) as idle:
                if not idle:
                    return 'jobs_busy'
                return await self._apply(snapshot, previous)

    async def _apply(self, snapshot, previous, *, imported=False):
        from .auth_status import CHECKING
        from .pixiv_read_client import CookieSourceRejected
        from .managed_network_stop_gate import ManagedNetworkGateStorageError

        binding = self.binding
        if (previous.managed_downloads is not None and
                snapshot.save_parent != binding.launch_snapshot.save_parent):
            return 'restart'
        if snapshot == binding.launch_snapshot and not previous.closing:
            binding.request_cookie_check()
            return 'unchanged'
        try:
            values = await asyncio.to_thread(self._settings_for, snapshot)
        except CookieSourceRejected:
            return 'cookie'
        except NativeProfileConflict:
            return 'conflict'
        except ManagedNetworkGateStorageError:
            return 'storage'
        except Exception:
            return 'failed'

        binding._applying_profile = True
        try:
            # Drain auth/following and discovery before closing any of
            # their stores. Never publish two owners for the same roots.
            if not previous.closed:
                await previous.drain_startup_discovery()
            await binding.drain_profile_checks()
            if not previous.closed:
                await asyncio.to_thread(previous.close)
            binding.reset_profile_reader()
            replacement, startups = await asyncio.to_thread(self._replace, snapshot, values, previous)
            tray = previous.tray
            if tray is not None:
                tray.rebind(replacement)
                replacement.tray = tray
            binding._auth_profile_revision = snapshot.revision
            binding._recovery_restart_required = False
            binding.startup_auth_task = None
            for start in startups:
                start()
        except NativeProfileConflict:
            return 'conflict'
        except Exception:
            return 'failed'
        finally:
            binding._applying_profile = False
        binding.auth_status.publish(CHECKING)
        binding.start_startup_auth_check(startup=False, imported=imported)
        self._reload_shells(previous)
        return 'applied'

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
                        self.binding.close()
