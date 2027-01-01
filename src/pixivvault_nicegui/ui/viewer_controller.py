"""ランキングとライブラリが共有する、画像要求とビューア操作の結線。"""

from __future__ import annotations

import asyncio
import sqlite3
from logging import getLogger

from .artwork_status import DETAIL_UNCONFIRMED
from ..pixiv_read_client import ArtworkDetailUnconfirmed
from ..image_events import source_matches
from ..library_media_registry import PinnedLibraryImages
from ..preferences import PreferencesError
from ..services import ApplicationServices
from ..state import GalleryState
from ..viewer_metadata import author_browse_available, viewer_borrow_enabled
from .artwork_viewer import ArtworkViewer
from .global_shortcuts import install_global_shortcuts
from .viewer_spread import spread_pages


_SPREAD_DEFAULTS = {'viewer_layout': 'single', 'viewer_binding': 'right', 'viewer_cover': '1',
                    'viewer_local_preload': '1'}


class ViewerController:
    def _init_viewer(self, services: ApplicationServices, state: GalleryState, host,
                     *, test_id: str = 'gallery-viewer', image_test_id: str = 'viewer-image',
                     bind_host_escape: bool = True) -> None:
        self.services = services
        self._viewer_state = state
        self._viewer_active = True
        self._image_token = None
        self._image_url = ""
        self._displayed_gif = None
        self._decoded_generation = None
        self._decoded_identity = None
        self._decoded_quality = None
        self._quality = 'view'  # Original pixels require an explicit user click.
        self._quality_available = False
        self._original_failed = False
        # Keep a request identity across replacement GalleryState instances (reload).
        # A state generation alone can be reused and accept a stale browser load event.
        self._request_serial = 0
        self._open_serial = 0
        self._history_write = None
        self._history_recorded_serial = None
        self._history_pending_serial = None
        self.detail_open = False
        self._spread_settings = _SPREAD_DEFAULTS.copy()
        self._spread_space = False
        self._spread_animation = False
        self._spread_wide_pages = set()
        self._spread_choice = None
        self._spread_turn = self._spread_effective_page = None
        self._spread_sizes = {}
        self._spread_peer = None
        self._spread_peer_result = None
        self._local_warm_task = self._local_warm_pending = None
        self._local_step = 1
        self._viewer_host = host
        self._folder_request = self._folder_target = None
        self._page_saved = None
        self._author_browser = None
        self._detail_cache = {}
        self._stage2_read = None
        self._stage2_pin = None
        self._stage2_task = None
        self._stage2_detail_task = None
        self._stage2_selection = None
        self._stage2_failure = None
        self._detail_reader = None
        self._detail_pending = set()
        self.viewer = ArtworkViewer(
            lambda: self.move_page(-1), lambda: self.move_page(1),
            self.close_viewer, self.toggle_details, self.request_image,
            on_previous_work=lambda: self.move_work(-1),
            on_next_work=lambda: self.move_work(1),
            on_spread=self._change_spread,
            test_id=test_id, image_test_id=image_test_id,
        )
        from ..viewer_save import ViewerSave
        self._viewer_save = ViewerSave(services)
        from .pixiv_action_buttons import PixivActionButtons
        with self.viewer.root:
            self._pixiv_actions = PixivActionButtons(services,
                bookmark_button=self.viewer.bookmark_button, follow_button=self.viewer.follow_button,
                notice=self.viewer.action_status, prefix='viewer-action')
        self.viewer.author_button.on('click', self._open_author)
        self.viewer.context_items['author'].on('click', self._open_author)
        self.viewer.download_button.props('data-testid=viewer-download')
        click_generation = (
            f"""event => {{
                const root = document.getElementById('{self.viewer.root.html_id}');
                if (root) emit(root.dataset.saveGeneration);
            }}"""
        )
        self.viewer.download_button.on('click', self._save_visible_work,
            js_handler=f"""() => {{
                const root = document.getElementById('{self.viewer.root.html_id}');
                if (root) emit(root.dataset.spreadActionPage ?
                    {{serial:root.dataset.saveGeneration, page:root.dataset.spreadActionPage}} : root.dataset.saveGeneration);
            }}""")
        self.viewer.context_items['folder'].on('click', self._viewer_open_folder, js_handler=click_generation)
        self.viewer.context_items['hide'].on('click', self._viewer_hide, js_handler=click_generation)
        # Capture the browser's request identity at click time. A queued click
        # from a previous page must not request the newly selected original.
        self.viewer.quality_button.on('click', self._quality_clicked,
            js_handler=f"""event => {{
                const root = document.getElementById('{self.viewer.root.html_id}');
                if (!root) return;
                emit({{open: root.dataset.openSerial, serial: root.dataset.qualitySerial,
                       work: root.dataset.qualityWork, page: root.dataset.spreadActionPage || root.dataset.qualityPage}});
            }}""")
        self._recovery = {}
        for area, (_, retry, own, _) in (('page', self.viewer.page_recovery),
                                         ('detail', self.viewer.detail_recovery)):
            for button, use_own in ((retry, False), (own, True)):
                button.on('click', lambda event, key=area, choice=use_own:
                          self._recover_viewer(key, event.args, choice),
                          js_handler='event => emit(event.currentTarget.dataset.recovery)')
        self.dialog = self.viewer.dialog
        self.viewer_image = self.viewer.image
        self.description = self.viewer.description
        self.viewer_counter = self.viewer.counter
        self.image_status = self.viewer.image_status
        self.retry_button = self.viewer.retry_button
        self.previous_page = self.viewer.previous_page
        self.next_page = self.viewer.next_page
        self.viewer.root.props["data-pv-viewer-shortcuts"] = "true"
        install_global_shortcuts(self.viewer.root.client)
        self.viewer.root.on("keydown", self._on_key, js_handler="""(event) => {
            const tag = event.target?.tagName?.toLowerCase();
            if (event.repeat || event.isComposing || event.keyCode === 229 ||
                event.ctrlKey || event.altKey || event.metaKey ||
                ['input','textarea','select'].includes(tag) || event.target?.isContentEditable) return;
            const key = event.key.toLowerCase();
            if (!['arrowleft','arrowright','pageup','pagedown','i','tab','escape'].includes(key)) return;
            const menu = window.pvMenuOrigin;
            if (key === 'escape' && menu && event.currentTarget.contains(menu.ref.deref()) &&
                document.getElementById(menu.id)?.getClientRects().length) return;
            // Details and close are ordered by the same server-side viewer state.
            event.preventDefault(); event.stopPropagation(); emit(key);
        }""")
        if bind_host_escape:
            self._bind_viewer_escape(host)
        self.viewer_image.on("load", self._image_loaded)
        self.viewer_image.on("error", self._image_failed)
        self.viewer.root.on('pv-spread-resize', self._spread_resize, js_handler='event => emit(event.detail)')
        self.viewer_image.on('spread-result', self._spread_result)
        self.viewer_image.on('spread-select', lambda event: self._select_spread_page(event.args))
        self.viewer.bind_transport()

    def _bind_viewer_escape(self, host):
        host.on("keydown.escape", lambda _: self.close_viewer()
                if self._viewer_state.viewer_open and not self.viewer.is_open else None)

    def set_viewer_active(self, active: bool) -> None:
        self._viewer_active = bool(active)
        if not active:
            self.close_viewer(restore_focus=False)
            if self._author_browser is not None:self._author_browser.hide()

    def open(self, work_id: str, page_no: int = 0) -> None:
        if self._viewer_active and self._viewer_state.open_artwork(work_id, page_no):
            self._read_spread_preferences()
            self._spread_wide_pages.clear()
            self._spread_choice = None
            register = getattr(self.services, 'register_foreground_view', None)
            if register is not None:register(self)
            self._open_serial += 1
            self._history_write = self._history_writer_for_open()
            self._clear_stage2()
            self._quality = 'view'
            self.detail_open = False
            self.viewer.set_details_open(False)
            self.update_viewer()

    def _viewer_work_ids(self) -> tuple[str, ...]:
        return tuple(art.work_id for art in self._viewer_state.visible_items)

    def _viewer_work_position(self):
        ids = self._viewer_work_ids()
        selected = self._viewer_state.selected_id
        return ids, ids.index(selected) if selected in ids else None

    def _open_viewer_work(self, work_id: str) -> None:
        self.open(work_id)

    def move_work(self, delta: int) -> None:
        if not self._viewer_active or self._viewer_state.closed or not delta:
            return
        ids, index = self._viewer_work_position()
        if index is not None and 0 <= index + delta < len(ids):
            self._open_viewer_work(ids[index + delta])

    def _sync_work_navigation(self) -> None:
        ids, index = self._viewer_work_position()
        visible = len(ids) > 1 and index is not None
        self.viewer.set_work_navigation(
            visible=visible,
            has_previous=bool(visible and index > 0),
            has_next=bool(visible and index + 1 < len(ids)),
        )

    def _set_page_saved(self, saved: bool | None) -> None:
        self._page_saved = saved
        self.viewer.set_saved_status(saved)

    def _read_spread_preferences(self):
        prefs = getattr(self.services, 'preferences', None)
        if prefs is not None:
            try:
                snapshot = prefs.snapshot()
                self._spread_settings = {key: snapshot.get_setting(key, default)
                                         for key, default in _SPREAD_DEFAULTS.items()}
                return snapshot.revision
            except (OSError, sqlite3.Error, PreferencesError):
                self._spread_settings = _SPREAD_DEFAULTS.copy()
        return None

    def _change_spread(self, key, value=None):
        if not self._viewer_active or not self._viewer_state.viewer_open:
            return
        if key == 'target':
            self._select_spread_page()
            return
        revision = self._read_spread_preferences()
        if value is None:
            current = self._spread_settings[key]
            value = {'single': 'spread', 'spread': 'single', '0': '1', '1': '0'}[current]
        prefs = getattr(self.services, 'preferences', None)
        self._spread_settings[key] = value
        try:
            if prefs is not None:
                prefs.set_setting(key, value, expected_revision=revision)
        except (OSError, sqlite3.Error, PreferencesError):
            self._read_spread_preferences()
            self._spread_settings['viewer_layout'] = 'single'
            self.viewer.set_status('設定の保存に失敗しました。')
        self._sync_spread()

    def _spread_resize(self, event):
        if type(event.args) is bool and self._spread_space != event.args:
            self._spread_space = event.args
            if self._viewer_state.viewer_open:
                self._sync_spread()

    def _spread_group(self, anchor=None):
        state = self._viewer_state
        if anchor is None:
            anchor = state.selected_page
        if (state.selected_artwork is None or self._spread_settings['viewer_layout'] != 'spread' or not self._spread_space
                or self._spread_animation):
            return (anchor,)
        return spread_pages(state.selected_artwork.page_count, anchor,
                            cover=self._spread_settings['viewer_cover'] == '1', singles=self._spread_wide_pages)

    def _shown_spread(self):
        group = self._spread_group()
        if self._spread_peer_result not in ('ready', 'failed'):
            return (self._viewer_state.selected_page,)
        return group

    def _spread_image_url(self, provider, work, page):
        if self._local_view_provider(provider, work):
            return provider.shelf_view_url(work, page)
        return provider.url(work, page, 'view')

    def _sync_spread(self):
        state = self._viewer_state
        art = state.selected_artwork
        if art is None:
            return
        anchor = state.selected_page
        settings = self._spread_settings
        enabled = settings['viewer_layout'] == 'spread'
        group = self._spread_group()
        peer = (next((page for page in group if page != anchor), None)
                if self._image_url and state.image_status != 'error' else None)
        if peer != self._spread_peer:
            self._spread_peer, self._spread_peer_result = peer, None
            self.viewer_image.props['pair_src'] = ''
            if peer is not None:
                try:
                    url = self._spread_image_url(self._viewer_provider(), art.work_id, peer)
                    if not url.startswith('/media/'):
                        raise ValueError('viewer media must be loopback')
                    self.viewer_image.props['pair_src'] = f'{url}#spread-{self._request_serial}-{peer}'
                except (AttributeError, OSError, ValueError, RuntimeError):
                    self._spread_peer_result = 'failed'
            self.viewer_image.props['local_preload_sources'] = []
        rtl = settings['viewer_binding'] == 'right'
        target = self._spread_target() if (self._spread_peer_result == 'ready'
                                          and self._decoded_generation == self._request_serial) else None
        self.viewer.root.props['data-spread-action-page'] = str(target) if target is not None else ''
        effective_page = anchor if target is None else target
        if self._spread_effective_page != effective_page:
            self._spread_effective_page = effective_page
            self._set_page_saved(None)
            self.viewer.context_items['folder'].disable()
            self._prepare_viewer_folder(state, art, effective_page)
        if enabled and effective_page in self._spread_sizes:
            self.viewer.set_detail_resolution(*self._spread_sizes[effective_page])
        self.viewer_image.props.update(spread_enabled=enabled, spread_rtl=rtl, main_page=anchor + 1,
                                       pair_page=peer + 1 if peer is not None else 0,
                                       pair_unavailable=peer is not None and not self.viewer_image.props.get('pair_src'),
                                       action_page=target + 1 if target is not None else 0)
        reason = ''
        if enabled and self._image_url:
            if self._spread_animation or anchor in self._spread_wide_pages or any(
                    page in self._spread_wide_pages for page in spread_pages(
                        art.page_count, anchor, cover=settings['viewer_cover'] == '1')):
                reason = 'この画像は単ページで表示しています'
            elif not self._spread_space:
                reason = '画面幅が狭いため単ページで表示しています'
        self.viewer.set_spread_controls(enabled=enabled, rtl=rtl, cover=settings['viewer_cover'] == '1',
                                        pair=peer is not None, target=target + 1 if target is not None else None,
                                        reason=reason)
        if self._spread_peer_result == 'failed' and state.image_status == 'ready':
            self.viewer.retry_button.set_visibility(True)
        self._sync_page_navigation()
        self._sync_page_position()
        self._flush_spread_turn()

    def _spread_result(self, event):
        result = event.args
        if not isinstance(result, dict) or result.get('owner') != self.viewer_image.props['request_id']:
            return
        if not self._viewer_state.viewer_open:
            return
        if result.get('source') == self._image_url and result.get('status') in ('wide', 'ready'):
            page = self._viewer_state.selected_page
        elif (self._spread_peer is not None and result.get('source') == self.viewer_image.props.get('pair_src')
              and result.get('status') in ('wide', 'ready', 'failed')):
            page = self._spread_peer
            self._spread_peer_result = result['status']
        else:
            return
        if result['status'] == 'wide':
            self._spread_wide_pages.add(page)
        size = result.get('size')
        if isinstance(size, list) and len(size) == 2 and all(type(v) is int and v > 0 for v in size):
            self._spread_sizes[page] = tuple(size)
        self._sync_spread()

    def _spread_target(self):
        group = self._shown_spread()
        if self._spread_peer_result == 'ready' and self._decoded_generation == self._request_serial:
            return self._spread_choice if self._spread_choice in group else group[0]
        return self._viewer_state.selected_page

    def _select_spread_page(self, selection=None):
        group = self._shown_spread()
        if len(group) != 2 or self._spread_peer_result != 'ready' or self._decoded_generation != self._request_serial:
            return
        if selection is None:
            page = next(page for page in group if page != self._spread_target())
        elif (isinstance(selection, dict) and selection.get('owner') == self.viewer_image.props['request_id']
              and type(selection.get('page')) is int and selection['page'] - 1 in group):
            page = selection['page'] - 1
        else:
            return
        self._spread_choice = page
        self._sync_spread()

    def _spread_step(self, delta):
        if delta not in (-1, 1):
            return delta
        group = self._shown_spread()
        edge = group[0] if delta < 0 else group[-1]
        return edge + delta - self._viewer_state.selected_page

    def _defer_spread_turn(self, delta):
        if delta in (-1, 1) and self._spread_peer is not None and self._spread_peer_result is None:
            self._spread_turn = (self._request_serial, delta)
            return True
        return False

    def _flush_spread_turn(self):
        if self._spread_turn is None or self._viewer_state.image_status == 'loading' or (
                self._spread_peer is not None and self._spread_peer_result is None):
            return
        serial, delta = self._spread_turn
        self._spread_turn = None

        def turn():
            if self._viewer_state.viewer_open and self._request_serial == serial:
                self.move_page(delta)

        asyncio.get_running_loop().call_soon(turn)

    def _sync_page_position(self):
        art = self._viewer_state.selected_artwork
        if art is not None:
            self.viewer.set_page_position(self._shown_spread(), art.page_count, self._viewer_reading_position())

    def _viewer_reading_position(self):
        return None

    def _page_navigation_edges(self, group):
        count = self._viewer_state.selected_artwork.page_count
        return count > 1, group[0] > 0, group[-1] + 1 < count

    def _sync_page_navigation(self):
        visible, previous, following = self._page_navigation_edges(self._shown_spread())
        self.previous_page.set_visibility(visible)
        self.next_page.set_visibility(visible)
        self.previous_page.set_enabled(previous)
        self.next_page.set_enabled(following)

    def move_page(self, delta: int) -> None:
        if self._stage2_failure is not None or self._stage2_pin is None and self._stage2_task is not None:
            return
        if self._defer_spread_turn(delta):
            return
        if self._viewer_active and self._viewer_state.viewer_open and self._viewer_state.move_page(self._spread_step(delta)):
            self._local_step = 1 if delta > 0 else -1
            self._spread_choice = None
            self._quality = 'view'
            self.detail_open = False
            self._stage2_detail_task = None
            self.viewer.set_details_open(False)
            self.update_viewer(use_preload=delta == 1 or self._spread_settings['viewer_layout'] == 'spread')

    def update_viewer(self, *, use_preload: bool = False) -> None:
        state = self._viewer_state
        art = state.selected_artwork
        if art is None or state.closed or not self._viewer_active:
            return
        self._hide_recovery()
        self._spread_peer = self._spread_peer_result = None
        self.viewer.set_metadata(art, state.selected_page)
        self._sync_work_navigation()
        self._set_page_saved(None)
        self.viewer.author_button.set_enabled(
            not self._viewer_display_only(art.work_id)
            and author_browse_available(self.services, self._viewer_reader(), art.author_id))
        self.viewer.set_context_target(art, hide_ok=(not self._viewer_display_only(art.work_id)
            and getattr(self.services,'recommendations',None) is not None),
                                       folder_ok=False)
        self.viewer.context_items['author'].set_enabled(self.viewer.author_button.enabled)
        page_no = state.selected_page
        # Defer folder resolution until after the new page image finishes loading
        # so external_target() does not compete with GET/HEAD /media/... on turns.
        self._folder_request = object()
        self._folder_target = None
        if self._viewer_display_only(art.work_id):
            self._pixiv_actions.clear()
        else:
            self._pixiv_actions.bind(art.work_id, art.author_id, author_name=art.author,
                **({'confirm_unknown': True} if self._uses_stage2(art.work_id) else {}),
                is_current=lambda: (self._viewer_active and self._viewer_state is state
                    and not state.closed and state.viewer_open
                    and state.selected_artwork == art and state.selected_page == page_no))
        # Publish modal ownership before either the static source or the
        # asynchronous animation placeholder can enter its loading state.
        if not self.viewer.is_open:
            self.viewer.root.props('data-viewer-pending=true aria-hidden=false')
        self.request_image(use_preload=use_preload)

    def _viewer_provider(self):
        return self._stage2_pin or getattr(self, '_image_provider', self.services.images)

    def _viewer_display_only(self, work_id):
        return False

    def _uses_stage2(self, work_id):
        return not self._viewer_display_only(work_id) and viewer_borrow_enabled(self.services, work_id)

    def _hide_recovery(self, area=None):
        for key in tuple(getattr(self, '_recovery', ())):
            if area is None or area == key:
                del self._recovery[key]
                getattr(self.viewer, key + '_recovery')[0].set_visibility(False)

    def _clear_stage2(self):
        self._hide_recovery()
        self._stage2_selection = None
        self._stage2_read = None
        self._stage2_task = None
        self._stage2_detail_task = None
        self._stage2_failure = None
        if self._stage2_pin is not None:
            self._stage2_pin.close()
            self._stage2_pin = None

    def _stage2_current(self, selection):
        state, work_id, serial, vault, reader = selection
        return (self._stage2_selection is selection and self._viewer_active
            and not getattr(self.services, 'closing', False)
            and self._viewer_state is state and not state.closed and state.selected_id == work_id
            and self._open_serial == serial and getattr(self.services, 'external_vault', None) is vault
            and self._viewer_reader() is reader and self._uses_stage2(work_id))

    def _start_stage2(self, *, details_only=False, own_once=False):
        from ..premium_read import VaultError
        from ..viewer_metadata import ViewerRead
        state = self._viewer_state
        art = state.selected_artwork
        vault = getattr(self.services, 'external_vault', None)
        reader = self._viewer_reader()
        selection = (state, art.work_id, self._open_serial, vault, reader)
        self._hide_recovery()
        self._stage2_selection = selection
        auth_epoch = getattr(reader, '_auth_epoch', None)
        if not details_only and self._stage2_pin is not None:
            self._stage2_pin.close()
            self._stage2_pin = None
        self._stage2_failure = None
        self._stage2_detail_task = None

        def check():
            if (not self._stage2_current(selection)
                    or own_once and getattr(reader, '_auth_epoch', None) != auth_epoch):
                raise VaultError('stale-session')
            source_check = getattr(self, '_viewer_source_check', None)
            if source_check is not None:
                source_check(art.work_id)

        known_animation = False
        is_animation = getattr(self._viewer_provider(), 'is_animation', None)
        if callable(is_animation):
            try:
                known_animation = is_animation(art.work_id) is True
            except (KeyError, ValueError, RuntimeError):
                pass
        if self._stage2_read is not None and self._stage2_read.kind == 2:
            known_animation = True
        self._stage2_read = read = ViewerRead(vault, reader, art.work_id, art.author_id,
            restriction=art.x_restrict, known_multiple=art.page_count > 1,
            known_animation=known_animation, checkpoint=check, own_once=own_once)
        if details_only:
            self._request_stage2_details()
            return
        self._image_token = None
        self._image_url = ''
        self._decoded_generation = None
        self.viewer_image.set_source('', retain_previous=False)
        self.viewer.download_button.set_enabled(False)
        self.viewer.set_quality_mode('view', supported=False, ready=False)
        self.viewer.set_status('作品のページ情報を確認しています…')
        self._stage2_task = asyncio.create_task(
            self._load_stage2_pages(art, read, selection, state.selected_page))

    async def _load_stage2_pages(self, art, read, selection, page_no):
        from dataclasses import replace
        try:
            pages = await asyncio.to_thread(read.prepare_pages, page_no)
            if not self._stage2_current(selection) or self._viewer_state.selected_page != page_no:
                return
            read.require_current_view()
            art = replace(art, title=read.title or art.title, author=read.author or art.author,
                author_id=read.author_id or art.author_id, page_count=read.page_count,
                thumbnail_url=art.thumbnail_url or read.thumbnail_url)
            observer = getattr(self, '_viewer_image_observer', None)
            options = {'view_observer': observer} if observer is not None else {}
            self._stage2_pin = self.services.acquire_viewer_images(art, read, pages, **options)
            self._viewer_state.resolve_selected_artwork(art)
            resolved = getattr(self, '_stage2_author_pages_resolved', None)
            if resolved is not None:
                resolved(art)
            self._stage2_task = None
            self.update_viewer()
            if self.detail_open:
                self._request_stage2_details()
        except Exception as error:
            if self._stage2_current(selection):
                self._stage2_task = None
                self._show_stage2_failure(error)

    def _offer_recovery(self, error, *, details_only, own_once=False):
        from uuid import uuid4
        from ..premium_read import BorrowedReadUnavailable, WAIT_CODES
        from ..viewer_metadata import pixiv_url
        from .network_stop_message import refusal_kind
        area = 'detail' if details_only else 'page'
        state = self._viewer_state
        reader = self._viewer_reader()
        selection = self._stage2_selection
        code = getattr(error, 'code', None)
        blocked = (refusal_kind(error) in ('stopped', 'unknown')
                   or getattr(error, 'status_code', None) in (401, 403, 429)
                   or code in ('vault-state-unavailable', 'socket-shutdown-unverified',
                               'premium-recovery-failed', 'stale-session')
                   or getattr(self.services, 'process_rate_stopped', False))
        retry_ok = not blocked and not getattr(error, 'retry_seconds', None)
        own_ok = (not blocked and not own_once and isinstance(error, BorrowedReadUnavailable)
                  and error.may_use_own and (error.reason or code) not in WAIT_CODES)
        row, retry, own, link = getattr(self.viewer, area + '_recovery')
        token = uuid4().hex
        for button, available in ((retry, retry_ok), (own, own_ok)):
            button.props['data-recovery'] = token
            button.set_visibility(available)
        url = pixiv_url(state.selected_id)
        link.props['href'] = url or ''
        link.set_visibility(bool(url))
        row.set_visibility(True)
        page, serial = state.selected_page, self._open_serial
        epoch = getattr(reader, '_auth_epoch', None)

        def recover(use_own):
            if (not (own_ok if use_own else retry_ok) or self._open_serial != serial
                    or self._viewer_state is not state or not self._viewer_active or state.closed
                    or not state.viewer_open or state.selected_page != page
                    or self._viewer_reader() is not reader or getattr(reader, '_auth_epoch', None) != epoch
                    or getattr(self.services, 'closing', False) or getattr(self.services, 'process_rate_stopped', False)
                    or details_only and not self.detail_open
                    or selection is not None and not self._stage2_current(selection)):
                return
            self._hide_recovery(area)
            if selection is not None:
                try:
                    self._stage2_read.require_current_view()
                except Exception:
                    message = '取得元が変わりました。閉じて作品を選び直してください。'
                    if details_only:
                        self.viewer.detail_status.set_text(message)
                    else:
                        self.viewer.set_status(message)
                    return
            if selection is None:
                # Non-borrowed details use the existing per-reader cache and request fence.
                self.detail_open = False
                self.toggle_details()
            elif details_only:
                # A detail-only choice must not invalidate the displayed image's lease.
                from ..viewer_metadata import ViewerRead
                art = state.selected_artwork
                def check():
                    from ..premium_read import VaultError
                    if (not self._stage2_current(selection) or not self.detail_open
                            or state.selected_page != page or getattr(reader, '_auth_epoch', None) != epoch):
                        raise VaultError('stale-session')
                    source_check = getattr(self, '_viewer_source_check', None)
                    if source_check is not None:
                        source_check(art.work_id)
                read = ViewerRead(selection[3], reader, art.work_id, art.author_id,
                                  restriction=art.x_restrict, own_once=use_own or own_once, checkpoint=check)
                self._request_stage2_details(read)
            else:
                self._start_stage2(own_once=use_own or own_once)

        self._recovery[area] = token, recover

    def _recover_viewer(self, area, token, use_own):
        pending = self._recovery.get(area)
        if pending and pending[0] == token:
            pending[1](use_own)

    def _show_stage2_failure(self, error, *, details_only=False, read=None):
        from ..premium_read import BorrowedReadUnavailable, unavailable_message
        from .network_stop_message import refusal_kind, refusal_message
        choice = isinstance(error, BorrowedReadUnavailable)
        # A stop, a busy record or an unreadable one says so instead of a bare failure.
        message = (error.message() if choice else
                   refusal_message(error) if refusal_kind(error) else
                   unavailable_message(getattr(error, 'code', None))
                   or '作品の情報を取得できませんでした。')
        own_once = (read or self._stage2_read).own_once
        if own_once and not refusal_kind(error):
            message = '自分のアカウントでは作品情報を取得できませんでした。' + (
                unavailable_message(getattr(error, 'code', None)) or '')
        self._offer_recovery(error, details_only=details_only, own_once=own_once)
        if details_only:
            self.viewer.set_detail_loading(False)
            self.viewer.detail_status.set_text(message)
        else:
            self.viewer.set_status(message)
            self.dialog.open()
        if not details_only:
            self._stage2_failure = True

    def _request_stage2_details(self, read=None):
        if self._stage2_detail_task is not None:
            return
        self._hide_recovery('detail')
        self.viewer.set_detail_loading(True)
        self.viewer.detail_status.set_text('詳細を取得しています…')
        self._stage2_detail_task = asyncio.create_task(
            self._load_stage2_details(read or self._stage2_read, self._stage2_selection,
                                      self._viewer_state.selected_page))

    async def _load_stage2_details(self, read, selection, page_no):
        def current():
            return (self._stage2_current(selection) and self.detail_open
                    and self._viewer_state.selected_page == page_no
                    and self._stage2_detail_task is asyncio.current_task())
        try:
            data = await asyncio.to_thread(read.details)
            if current():
                read.require_current_view()
                art = self._viewer_state.selected_artwork
                for key, value in (('tags', art.tags or None), ('create_date', art.create_date),
                                   ('bookmarkCount', art.bookmark_count)):
                    if data[key] is None:
                        data[key] = value
                self._show_detail(data)
                if read.author_id and not art.author_id:
                    self._pixiv_actions.bind(art.work_id, read.author_id, author_name=read.author or art.author,
                        confirm_unknown=True, is_current=lambda: self._stage2_current(selection))
        except Exception as error:
            if current():
                self._show_stage2_failure(error, details_only=True, read=read)
        finally:
            if self._stage2_detail_task is asyncio.current_task():
                self._stage2_detail_task = None

    def _viewer_image_url(self, provider, work_id, page_no):
        url = provider.url(work_id, page_no, self._quality)
        candidates = self.viewer_image.props.get('local_preload_sources', ())
        if self._quality == 'view' and self._local_view_provider(provider, work_id) and any(
                source.startswith(url + '&shelf_media=') for source in candidates):
            try:
                return provider.shelf_view_url(work_id, page_no) or url
            except (OSError, ValueError, RuntimeError):
                pass  # The normal foreground path still owns this selection.
        return url

    def _local_view_provider(self, provider, work):
        return (isinstance(provider, PinnedLibraryImages) and provider.shelf_can_open(work))

    def request_image(self, *, use_preload: bool = False) -> None:
        state = self._viewer_state
        art = state.selected_artwork
        self._unread_display_identity = None
        if art is None or state.closed or not self._viewer_active:
            return
        if self._stage2_pin is not None and not self._stage2_current(self._stage2_selection):
            self._clear_stage2()
        if self._uses_stage2(art.work_id) and self._stage2_pin is None:
            provider = self._viewer_provider()
            is_remote = getattr(provider, 'is_remote_view', None)
            try:
                local_view = callable(is_remote) and is_remote(art.work_id) is False
            except (KeyError, ValueError, RuntimeError):
                local_view = False
            if not local_view:
                if self._stage2_task is None and self._stage2_failure is None:
                    self._start_stage2()
                return
        self._displayed_gif = None
        self._decoded_generation = None
        self._image_token = state.begin_request(art.work_id)
        # The new state token is not bound to the previous image URL. Invalidate
        # old browser events even if provider preflight fails before set_source.
        self._image_url = ''
        self._request_serial += 1
        self._spread_peer = self._spread_peer_result = None
        self._spread_turn = None
        self._spread_effective_page = state.selected_page
        self._spread_sizes.clear()
        self._original_failed = False
        # Zoom/pan belong to the decoded page, never to a retained previous frame
        # or a pending GIF/HTTP request.
        self.viewer.reset_zoom()
        self.viewer.root.props['data-open-serial'] = str(self._open_serial)
        self.viewer.root.props['data-save-generation'] = str(self._request_serial)
        self.viewer.root.props['data-quality-serial'] = str(self._request_serial)
        self.viewer.root.props['data-quality-work'] = art.work_id
        self.viewer.root.props['data-quality-page'] = str(state.selected_page)
        self.viewer.root.update()
        self.viewer.download_button.set_enabled(False)
        self.viewer.download_button.set_text("個別DL")
        # fragment はHTTPへ送られず、既存cacheを保って要求世代を照合できる。
        provider = self._viewer_provider()
        local_view = self._local_view_provider(provider, art.work_id)
        self.viewer_image.props['local_preload'] = local_view or self._has_shelf_renderer()
        supports = getattr(provider, 'supports_original', None)
        try:
            self._quality_available = bool(callable(supports) and supports(art.work_id))
        except Exception:
            self._quality_available = False
        if not self._quality_available:
            self._quality = 'view'
        self.viewer.set_quality_mode(self._quality, supported=self._quality_available, ready=False)
        try:
            animation = getattr(provider,'is_animation',lambda wid:False)(art.work_id)
            self._spread_animation = animation
            url = None if animation else self._viewer_image_url(provider, art.work_id, state.selected_page)
        except Exception:
            # A closed/missing provider can fail before a new source is set.
            # Fail this request and discard the previous work's visible frame.
            state.finish_image(self._image_token, success=False)
            self._image_token = None
            self._image_url = ''
            self._decoded_identity = None
            self._decoded_quality = None
            self._quality = 'view'
            self._quality_available = False
            self.viewer_image.set_source('', retain_previous=False)
            self.viewer_image.props['aria-busy'] = 'false'
            self.viewer.root.props['data-viewer-pending'] = 'false'
            self.viewer.root.update()
            self.viewer.set_quality_mode('view', supported=False, ready=False)
            self.viewer.set_status('画像を準備できませんでした。画像を再読込してください', error=True)
            self.dialog.open()
            return
        if animation:
            self._quality='view'
            self._quality_available=False
            self.viewer.set_quality_mode('view',supported=False,ready=False)
            # GIF rendering finishes asynchronously; invalidate the previous
            # still image immediately, including when GIF decoding fails.
            self._image_url = 'viewer-gif-'+str(self._request_serial)
            self.viewer_image.set_source('', event_source=self._image_url,
                                         retain_previous=False, awaiting_source=True)
            self.viewer_image.props['aria-busy'] = 'true'
            self.viewer.root.props['data-viewer-pending'] = 'false' if self.viewer.is_open else 'true'
            self.viewer.root.update()
            self.viewer.set_status('')
            self._sync_spread()
            self._animation_task=asyncio.create_task(self._load_viewer_gif(provider,art,self._request_serial))
            return
        self._image_url = url + f"#request-{self._image_token.generation}-{self._request_serial}"
        saved_identity = getattr(self, '_saved_display_identity', None)
        if saved_identity is not None:
            self._unread_display_identity = saved_identity(art.work_id, state.selected_page)
        self.viewer.root.props['data-viewer-pending'] = 'false' if self.viewer.is_open else 'true'
        self.viewer.root.update()
        self.viewer_image.set_source(
            self._image_url,
            retain_previous=self._decoded_identity == (art.work_id, state.selected_page),
            use_preload=use_preload or local_view and self._quality == 'view',
        )
        self.viewer_image.props["aria-busy"] = "true"
        self.viewer.set_status("")
        self._sync_spread()
        self._prefetch_next_view_page(before_decode=True)

    async def _load_viewer_gif(self,provider,art,generation):
        def current():
            return (self._viewer_active and not self._viewer_state.closed and self._viewer_state.viewer_open
                    and not self.viewer_image.is_deleted and not self.viewer.client.is_deleted
                    and self._request_serial==generation and self._viewer_state.selected_artwork==art)
        try:
            display=await asyncio.to_thread(provider.display_animation,art.work_id)
            if not current():return
            if display.record.remote_id!=art.work_id or (art.author_id and display.record.author_id!=art.author_id):
                raise ValueError('displayed animation identity changed')
            self._displayed_gif=display
            # The exact server-owned bytes displayed here are also the save input.
            # Emit a short request identity, not the potentially large data URI.
            self.viewer_image.set_gif(display.data, event_source=self._image_url)
        except Exception:
            if current():
                self._displayed_gif=None
                self._viewer_state.finish_image(self._image_token,success=False)
                self.viewer_image.props['awaiting_source']=False
                self.viewer_image.props['aria-busy']='false'
                self.viewer.set_status('うごイラを読み込めませんでした',error=True)
                self.viewer.download_button.disable()
                self.dialog.open()
                if art is not None and self._page_saved is None and self._folder_target is None:
                    self._prepare_viewer_folder(self._viewer_state, art, self._viewer_state.selected_page)
                if self._spread_settings['viewer_layout'] == 'spread':
                    self._sync_spread()

    def _history_writer_for_open(self):
        storage = (getattr(self, '_history_storage', None)
                   or getattr(self.services, 'discovery', None)
                   or getattr(self.services, 'learning', None))
        factory = getattr(storage, 'displayed_view_writer', None)
        if factory is not None:
            return factory()
        write = getattr(storage, 'record_view', None)
        if write is None:
            return None

        async def record(artwork, is_current):
            if is_current():
                await write(artwork.work_id, artwork=artwork)

        return record

    def _record_displayed_work(self):
        if self._viewer_display_only(self._viewer_state.selected_id):
            return
        serial = self._open_serial
        if serial in (self._history_recorded_serial, self._history_pending_serial):
            return
        art = self._viewer_state.selected_artwork
        write = self._history_write
        if write is None:
            return

        def running():
            return not getattr(self.services, 'closing', False)

        def still_displayed():
            return (serial == self._open_serial and self._viewer_active
                    and self._viewer_state.viewer_open and self._viewer_state.selected_id == art.work_id
                    and running())

        async def record():
            retry = False
            delay = 0.1
            try:
                while not retry or still_displayed():
                    if not running():
                        return
                    try:
                        await write(art, still_displayed if retry else running)
                    except Exception as error:
                        if not retry:
                            getLogger(__name__).warning('Viewing history write failed (%s)', type(error).__name__)
                            retry = True
                            continue
                        # An outstanding SQLite lock can outlive the immediate retry.
                        code = getattr(error, 'sqlite_errorcode', 0) or 0
                        if (code & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                            return
                        await asyncio.sleep(delay)
                        delay = min(2.0, delay * 2)
                    else:
                        if serial == self._open_serial:
                            self._history_recorded_serial = serial
                        return
            finally:
                if self._history_pending_serial == serial:
                    self._history_pending_serial = None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._history_pending_serial = serial
        loop.create_task(record())

    def _image_loaded(self, event) -> None:
        if (self._viewer_active and source_matches(event.args, self._image_url)
                and self._image_token is not None):
            if self._viewer_state.finish_image(self._image_token):
                self._decoded_generation = self._request_serial
                self._decoded_identity = (self._viewer_state.selected_artwork.work_id,
                                          self._viewer_state.selected_page)
                self._decoded_quality = self._quality
                self.viewer_image.style("opacity:1")
                self.viewer_image.props["aria-busy"] = "false"
                self.viewer.root.props["data-viewer-pending"] = "false"
                self.viewer.set_zoom_ready(True)
                self.viewer.set_quality_mode(self._quality, supported=self._quality_available, ready=True)
                self.viewer.set_status("")
                self.viewer.download_button.set_enabled(
                    not self._viewer_display_only(self._viewer_state.selected_id)
                    and getattr(self.services, 'managed_downloads', None) is not None
                    and not self._viewer_save.busy)
                self.dialog.open()
                self._record_displayed_work()
                record_unread = getattr(self.services, 'record_saved_display', None)
                identity = getattr(self, '_unread_display_identity', None)
                if record_unread is not None and identity is not None:
                    try:
                        record_unread(identity)
                        load_ai = getattr(self, '_load_displayed_ai_tags', None)
                        if load_ai is not None:
                            load_ai(identity)
                    except Exception as error:
                        getLogger(__name__).warning('New unread display update failed (%s)', type(error).__name__)
                if (self._stage2_pin is not None and self._stage2_read.first_page is not None
                        and self._stage2_current(self._stage2_selection)):
                    self._warm_stage2_pages()
                self._prepare_viewer_folder(
                    self._viewer_state,
                    self._viewer_state.selected_artwork,
                    self._spread_target(),
                )
                self._prefetch_next_view_page()

    def _warm_stage2_pages(self):
        read = self._stage2_read
        if read is None or read.pages_complete or self._stage2_task is not None:
            return
        selection = self._stage2_selection

        async def warm():
            try:
                await asyncio.to_thread(read.get_artwork_pages, read.work_id)
            except Exception as error:
                if self._stage2_current(selection):
                    self._show_stage2_failure(error)
            finally:
                if self._stage2_selection is selection:
                    self._stage2_task = None

        self._stage2_task = asyncio.create_task(warm())

    def _prefetch_next_view_page(self, *, before_decode: bool = False) -> None:
        """Warm one regular next page as soon as its page list is verified."""
        state = self._viewer_state
        artwork = state.selected_artwork
        if (not self._viewer_active or state.closed or not state.viewer_open
                or artwork is None or self._quality != 'view'
                or (not before_decode and self._decoded_generation != self._request_serial)):
            return
        client = getattr(self.viewer, 'client', None)
        if client is None or not client.has_socket_connection:
            return
        provider = getattr(self, '_stage2_pin', None) or getattr(
            self, '_image_provider', self.services.images)
        if isinstance(provider, PinnedLibraryImages) and provider.shelf_can_open(artwork.work_id):
            if not before_decode and self._spread_settings['viewer_local_preload'] == '1':
                self._local_warm_pending = (state, provider, self._request_serial, self._local_candidates(artwork))
                if self._local_warm_task is None:
                    self._local_warm_task = asyncio.create_task(self._warm_local_candidates())
            return
        if state.selected_page + 1 >= artwork.page_count:
            return
        try:
            if getattr(provider, 'is_animation', lambda _: False)(artwork.work_id):
                return
            prefetch_url = getattr(provider, 'prefetch_view_url', None)
            next_page = state.selected_page + 1
            if callable(prefetch_url):
                next_url = prefetch_url(artwork.work_id, next_page, before_decode=before_decode)
            elif not before_decode:
                next_url = provider.url(artwork.work_id, next_page, 'view')
            else:
                return
            # The app's existing loopback media route is the only permissible
            # speculative transport; never add an external browser request.
            if not isinstance(next_url, str) or not next_url.startswith('/media/'):
                return
        except Exception:
            return  # A speculative read must never break the visible page.
        self.viewer_image.set_preload_source(next_url)

    def _has_shelf_renderer(self):
        return False

    def _local_candidates(self, artwork):
        group = self._spread_group()
        step = self._local_step
        edge = group[-1] if step > 0 else group[0]
        ahead = range(edge + step, artwork.page_count if step > 0 else -1, step)
        candidates = [(artwork.work_id, page) for page in list(ahead)[:2]]
        if len(candidates) < 2:
            candidates.extend(self._local_adjacent_work(step))
        return candidates[:2]

    def _local_adjacent_work(self, step):
        return ()

    async def _warm_local_candidates(self):
        try:
            while self._local_warm_pending is not None:
                await asyncio.sleep(0.085)
                job, self._local_warm_pending = self._local_warm_pending, None
                if job is None:
                    return
                state, provider, serial, candidates = job

                def current():
                    return (self._viewer_active and self._viewer_state is state and state.viewer_open
                            and serial == self._request_serial and provider.shelf_is_current())

                def verified_source(work, page):
                    if provider.warm_shelf_page(work, page, current):
                        return provider.shelf_view_url(work, page, verified_only=True)
                    return ''

                sources = []
                for work, page in candidates:
                    if not current():
                        break
                    try:
                        source = await asyncio.to_thread(verified_source, work, page)
                        if source:
                            sources.append(source)
                    except (OSError, ValueError, RuntimeError):
                        continue
                if current() and sources:
                    self.viewer_image.props['local_preload_sources'] = sources
        finally:
            self._local_warm_task = None

    def _image_failed(self, event) -> None:
        if (self._viewer_active and source_matches(event.args, self._image_url)
                and self._image_token is not None):
            if self._viewer_state.finish_image(self._image_token, success=False):
                if self._displayed_gif is not None:
                    self._displayed_gif = None
                    self.viewer_image.set_source('', retain_previous=False)
                art = self._viewer_state.selected_artwork
                retained = (art is not None and self._decoded_identity ==
                            (art.work_id, self._viewer_state.selected_page))
                if self._quality == 'original':
                    # The last successfully decoded normal image is the only
                    # safe fallback. Do not label it as original resolution.
                    restored_original = retained and self._decoded_quality == 'original'
                    self._quality = 'original' if restored_original else 'view'
                    self._original_failed = not restored_original
                    self.viewer.set_quality_mode(self._quality, supported=self._quality_available,
                                                 ready=retained)
                    if retained and not restored_original:
                        self.viewer.quality_button.set_text('通常画質で再表示')
                        self.viewer.quality_button.props['aria-label'] = '通常画質で再表示'
                        self.viewer.quality_button.update()
                    self.viewer.set_status('原寸画像の再読込に失敗しました。直前の原寸画像を表示しています'
                                           if restored_original else
                                           '原寸画像を読み込めませんでした。通常画質で再表示できます'
                                           if retained else '原寸画像を読み込めませんでした。取得停止の表示や通信状態を確認してください',
                                           error=True)
                else:
                    if retained and self._decoded_quality == 'original':
                        self._quality = 'original'
                    self.viewer.set_quality_mode(self._quality,
                                                 supported=self._quality_available, ready=retained)
                    self.viewer.set_status('通常画質を読み込めませんでした。直前の原寸画像を表示しています'
                                           if retained and self._quality == 'original'
                                           else '画像を読み込めませんでした', error=True)
                self.viewer.set_zoom_ready(retained)
                self.viewer_image.props["aria-busy"] = "false"
                self.viewer.root.props["data-viewer-pending"] = "false"
                self.dialog.open()
                if art is not None and self._page_saved is None and self._folder_target is None:
                    self._prepare_viewer_folder(self._viewer_state, art, self._viewer_state.selected_page)
                if self._spread_settings['viewer_layout'] == 'spread':
                    self._sync_spread()

    def _quality_clicked(self, event) -> bool:
        """Accept only the page/request on which this browser click occurred."""
        state = self._viewer_state
        art = state.selected_artwork
        payload = getattr(event, 'args', None)
        if (art is None or not isinstance(payload, dict) or
                payload.get('open') != str(self._open_serial) or
                payload.get('serial') != str(self._request_serial) or
                payload.get('work') != art.work_id or
                payload.get('page') != str(self._spread_target())):
            return False
        return self.toggle_quality()

    def toggle_quality(self) -> bool:
        """Switch only the current decoded page, never prefetch every original."""
        state=self._viewer_state
        if (not self._viewer_active or state.closed or not state.viewer_open
                or state.selected_artwork is None or not self._quality_available
                or (self._quality == 'view' and not self._original_failed
                    and self._decoded_generation != self._request_serial)
                or self.viewer_image.props.get('aria-busy') != 'false'):
            return False
        target = self._spread_target()
        if target != state.selected_page:
            state.move_page(target - state.selected_page)
            self._spread_choice = target
            self._quality = 'original'
            self.update_viewer()
            return True
        if self._original_failed:
            self._original_failed = False
            self._quality = 'view'
            self.request_image()
            return True
        self._quality = 'view' if self._quality == 'original' else 'original'
        self.request_image()
        return True

    async def _save_visible_work(self, event):
        generation=self._request_serial
        art=self._viewer_state.selected_artwork
        anchor=self._viewer_state.selected_page
        page=self._spread_target()
        click = event.args
        matches = (click.get('serial') == str(generation) and click.get('page') == str(page)
                   if isinstance(click, dict) else click == str(generation) and self._spread_peer_result != 'ready')
        if (art is None or self._viewer_display_only(art.work_id) or not matches or self._viewer_save.busy
                or self.viewer_image.props.get('aria-busy')!='false'
                or self._decoded_generation!=generation):return
        def current():
            return (self._viewer_active and not self._viewer_state.closed and self._viewer_state.viewer_open
                    and self._request_serial==generation and self._viewer_state.selected_artwork==art
                    and self._viewer_state.selected_page==anchor and self._spread_target()==page)
        if not current():return
        self.viewer.download_button.set_enabled(False)
        self.viewer.download_button.set_text("DL中")
        try:
            if self._displayed_gif is not None:
                saved=await self._viewer_save.save_gif(self._displayed_gif,current)
            else:
                provider=getattr(self,"_image_provider",self.services.images)
                resolve=getattr(provider,'source_page_identity',None)
                identity=resolve(art.work_id,page) if callable(resolve) else None
                saved=await self._viewer_save.save_page(
                    art.work_id,page,art.page_count,art.author_id or None,current,
                    source_identity=identity)
            if current():
                if saved is not None:
                    self._folder_request = object()
                    self._set_page_saved(True)
                self.viewer.download_button.set_text("保存済" if saved is not None else "個別DL")
                self.viewer.set_status(('このうごイラをGIFで保存しました' if self._displayed_gif is not None else 'このページを保存しました')
                                       if saved is not None else '表示が変わりました。作品を確認してください')
                if saved is not None and getattr(saved,'export_error',False):
                    self.viewer.download_button.set_text('個別DL')
                    self.viewer.set_status('画像は保存済みですが、保存先への出力・履歴の記録に失敗しました。取得停止の表示や保存先の状態を確認してください',error=True)
                    self.viewer.retry_button.set_visibility(False)
        except Exception as error:
            if current():
                from ..job_failure import job_failure_text
                from ..managed_downloads import ManagedPageSelectionChanged
                changed = (isinstance(error, ManagedPageSelectionChanged)
                           or isinstance(error.__cause__, ManagedPageSelectionChanged))
                self.viewer.download_button.set_text("個別DL")
                self.viewer.set_status(
                    DETAIL_UNCONFIRMED if isinstance(error, ArtworkDetailUnconfirmed) else
                    job_failure_text('network_gate_busy') if getattr(error, 'reason_code', None) == 'network_gate_busy' else
                    "保存元が変更されたか隔離されています。ライブラリを再読込して、このページを開き直してください。"
                    if changed else "保存できませんでした。画面に取得停止の表示がないか、作品と保存先の状態を確認してください。",error=True)
                self.viewer.retry_button.set_visibility(False)  # Retry this save with 個別DL.
        finally:
            # Busy belongs to the in-flight save, not the old page. Re-enable a
            # new *decoded* page after it drains, without leaking old status.
            state=self._viewer_state
            if (self._viewer_active and not state.closed and state.viewer_open
                    and self.viewer_image.props.get('aria-busy')=='false'
                    and self._decoded_generation==self._request_serial):
                self.viewer.download_button.set_enabled(getattr(self.services,'managed_downloads',None) is not None)

    def toggle_details(self) -> None:
        if self._viewer_display_only(self._viewer_state.selected_id):
            return
        if self._viewer_active and self._viewer_state.viewer_open and not self._viewer_state.closed:
            self.detail_open = not self.detail_open
            self._hide_recovery('detail')
            self.viewer.set_details_open(self.detail_open)
            if self.detail_open:
                art=self._viewer_state.selected_artwork
                if art is not None and self._page_saved is None and self._folder_target is None:
                    self._prepare_viewer_folder(self._viewer_state, art, self._spread_target())
                if self._uses_stage2(art.work_id):
                    if self._stage2_read is None:
                        self._start_stage2(details_only=True)
                    elif (self._stage2_pin is not None or self._stage2_task is None
                            and self._stage2_failure is None):
                        self._request_stage2_details()
                    return
                key=(art.work_id,art.author_id)
                reader = self._viewer_reader()
                if reader is not self._detail_reader:
                    self._detail_reader = reader
                    self._detail_cache.clear()
                cached = self._detail_cache.get(key)
                details = cached.result() if cached is not None and cached.done() and not cached.cancelled() else None
                if details is not None:
                    self._show_detail(details)
                elif reader is not None and art.author_id and not (art.description and art.tags):
                    self.viewer.set_detail_loading(True)
                    self.viewer.detail_status.set_text('詳細を取得しています…')
                    request = (self._open_serial, id(reader), key)
                    if request not in self._detail_pending:
                        self._detail_pending.add(request)
                        # Retain the read before it starts. An explicit later
                        # open can reuse its result without any late UI update.
                        self._detail_cache[key] = asyncio.create_task(self._load_detail(art, reader, request))

    def _viewer_reader(self):
        return getattr(self.services,'live_client',None) or getattr(getattr(self.services,'ranking_source',None),'reader',None)

    def _show_detail(self, data):
        description = data['description']
        if description is None:
            description = '説明は不明'
        size = self._spread_sizes.get(self._spread_target(), (data['width'], data['height']))
        self.viewer.set_detail_values(
            description or '説明文はありません。',
            ('タグは不明',) if data['tags'] is None else data['tags'], data['create_date'],
            data['bookmarkCount'],data['viewCount'],*size,saved=self._page_saved)

    async def _load_detail(self, art, reader, request):
        from ..viewer_metadata import read_details
        serial, _, key = request

        def current():
            return (self._viewer_active and not self._viewer_state.closed and self._viewer_state.viewer_open
                    and self.detail_open and self._viewer_state.selected_artwork == art
                    and self._open_serial == serial and self._viewer_reader() is reader)

        completed = False
        try:
            if not current():
                return
            data = await asyncio.to_thread(read_details, reader, art.work_id, art.author_id)
            if current():
                self._show_detail(data)
            completed = True
            return data
        except Exception as error:
            if current():
                from .network_stop_message import refusal_kind, refusal_message
                self.viewer.set_detail_loading(False)
                self.viewer.detail_status.set_text(refusal_message(error) if refusal_kind(error) else
                                                   '詳細を取得できませんでした。通信状態を確認してください。')
                self._offer_recovery(error, details_only=True, own_once=True)
        finally:
            self._detail_pending.discard(request)
            if not completed and self._detail_cache.get(key) is asyncio.current_task():
                self._detail_cache.pop(key)

    def _prepare_viewer_folder(self, state, art, page_no):
        self._folder_request = request = object()
        self._folder_target = None
        if self._viewer_display_only(art.work_id):
            return
        desktop = getattr(self.services, 'desktop', None)
        can_open_desktop = getattr(desktop, 'launcher', None) is not None
        if not callable(getattr(self.services, 'acquire_library_images', None)):
            return

        def current():
            return (self._folder_request is request and self._viewer_active
                    and self._viewer_state is state and state.viewer_open and not state.closed
                    and not getattr(self.services, 'closing', False))

        provider = getattr(self, '_image_provider', self.services.images)

        async def resolve():
            from ..viewer_folders import viewer_work_storage
            if not current():
                return
            try:
                # A remote viewer uses original Pixiv page numbers. A local
                # pin may instead present a compact list of saved source pages.
                can_external = getattr(provider, 'can_open_external', None)
                source_order = (getattr(provider, 'token', None) is not None
                                and callable(can_external) and not can_external(art.work_id))
                saved, folder = await asyncio.to_thread(
                    viewer_work_storage, self.services, art, page_no, source_order=source_order)
            except Exception:
                return
            if current():
                self._set_page_saved(saved)
                if folder is not None and can_open_desktop and getattr(self.services, 'desktop', None) is desktop:
                    self._folder_target = (folder, art, page_no, source_order, desktop, current)
                    self.viewer.context_items['folder'].enable()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(resolve())

    def _viewer_say(self, message: str) -> None:
        self.viewer.action_status.set_text(message)
        self.viewer.action_status.set_visibility(bool(message))

    async def _viewer_hide(self, event):
        if self._viewer_display_only(self._viewer_state.selected_id):
            return
        """右クリックの「出さない」。おすすめ・ランキングと同じ非表示データへ 1 件書く。"""
        state = self._viewer_state
        art = state.selected_artwork
        serial = self._request_serial

        def current():
            return (self._viewer_active and self._viewer_state is state and state.viewer_open
                    and not state.closed and self._request_serial == serial
                    and not getattr(self.services, 'closing', False))

        if event.args != str(serial) or art is None or not current():
            return
        from ..hidden_works import HideUnavailable, set_hidden
        try:
            hidden = await asyncio.to_thread(set_hidden, self.services, art.work_id, True, is_current=current)
        except HideUnavailable:
            if current():
                self._viewer_say('出さない設定の保存先が未指定のため、変更できません。')
            return
        except Exception:
            if current():
                self._viewer_say('出さない設定を保存できませんでした。再読込してから再試行してください。')
            return
        if not current() or hidden is None:
            return
        self._viewer_say('次回から表示しません。')
        self._after_viewer_hide(art, hidden)

    def _after_viewer_hide(self, art, hidden) -> None:
        """一覧を持つビューアで、出さない結果を反映するためのフック。"""

    async def _viewer_open_folder(self, event):
        """Recheck the selected saved work before launching its folder."""
        from ..viewer_folders import viewer_work_folder
        generation = self._request_serial
        if event.args != str(generation) or self._folder_target is None:
            return
        folder, art, page_no, source_order, desktop, current = self._folder_target

        def current_request():
            return current() and generation == self._request_serial

        def open_folder():
            if not current_request():
                return
            if viewer_work_folder(self.services, art, page_no, source_order=source_order) != folder:
                raise ValueError('saved folder changed')
            if current_request():
                desktop.open_saved(folder)

        try:
            await asyncio.to_thread(open_folder)
        except Exception:
            if current_request():
                self.viewer.context_items['folder'].disable()
                self._folder_target = None
                self._viewer_say('保存フォルダを開けませんでした。')

    async def _open_author(self, event=None):
        art=self._viewer_state.selected_artwork
        await self._open_author_art(art)

    async def _open_author_art(self,art, *, saved_first=False):
        if art and self._viewer_display_only(art.work_id):
            return
        reader=self._viewer_reader()
        if (art is None or not self._viewer_active or self._viewer_state.closed
                or not art.author_id
                or (not saved_first and not author_browse_available(self.services, reader, art.author_id))):
            return
        if self._author_browser is not None and self._author_browser.reader is not reader:
            self._author_browser.close();self._author_browser=None
        if self._author_browser is None:
            from .author_browse_view import AuthorBrowseView
            with self._viewer_host:
                self._author_browser=AuthorBrowseView(self.services,reader,card_size=self._viewer_state.card_size)
        before_navigation = getattr(self, '_before_author_navigation', None)
        if callable(before_navigation):
            before_navigation()
        self._remember_author_origin()
        self.close_viewer(restore_focus=False)
        if saved_first:
            self._author_browser.show_saved(art.author_id, art.author, origin_viewer=self.viewer.root)
        else:
            await self._author_browser.show(art.author_id,art.author, origin_viewer=self.viewer.root)

    def _remember_author_origin(self):
        if not self.viewer.client.has_socket_connection:
            return
        self.viewer.client.run_javascript(f'''(() => {{
            const viewer = document.getElementById('{self.viewer.root.html_id}');
            if (viewer) {{
                viewer.pvAuthorOrigin = viewer.pvFocusOrigin;
                if (window.pvFocus.valid(viewer.pvAuthorOrigin))
                    viewer.pvAuthorOrigin.focus({{preventScroll:true}});
            }}
        }})()''')

    def _on_key(self, event) -> None:
        if (not self._viewer_active or not self._viewer_state.viewer_open
                or self._viewer_state.closed):
            return
        if event.args == "arrowleft":
            self.move_page(-1)
        elif event.args == "arrowright":
            self.move_page(1)
        elif event.args == "pageup":
            self.move_work(-1)
        elif event.args == "pagedown":
            self.move_work(1)
        elif event.args in {"i", "tab"}:
            self.toggle_details()
        elif event.args == "escape":
            if self.detail_open:
                self.toggle_details()
            else:
                self.close_viewer()

    def close_viewer(self, *, restore_focus: bool = True, park_decoded: bool = False) -> None:
        unregister = getattr(self.services, 'unregister_foreground_view', None)
        if unregister is not None:unregister(self)
        self._history_write = None
        self._clear_stage2()
        if self._image_token is None and not self._viewer_state.viewer_open and not self.viewer.has_opened:
            return
        self._folder_request = self._folder_target = None
        self.viewer.context_items['folder'].disable()
        self._pixiv_actions.clear()
        self._displayed_gif = None
        self._quality='view'
        self._quality_available=False
        self._original_failed=False
        self._decoded_identity=None
        self._decoded_quality=None
        self.viewer.set_quality_mode('view',supported=False,ready=False)
        self.viewer.download_button.set_enabled(False)
        self._viewer_state.close_viewer()
        self.dialog.close(restore_focus=restore_focus)
        self.viewer.root.props["data-viewer-pending"] = "false"
        self._image_token = None
        self._image_url = ""
        self.viewer_image.set_source("", **({"park_decoded": True} if park_decoded else {}))

    def _close_viewer_controller(self) -> None:
        unregister = getattr(self.services, 'unregister_foreground_view', None)
        if unregister is not None:unregister(self)
        self._history_write = None
        self._clear_stage2()
        self._pixiv_actions.close()
        self._displayed_gif = None
        self._quality='view'
        self._quality_available=False
        self._original_failed=False
        self._decoded_identity=None
        self._decoded_quality=None
        self.viewer.reset_zoom()
        self.viewer_image.set_source('')
        if self._author_browser is not None:self._author_browser.close()
        self._viewer_state.close()
        self._viewer_active = False
        self._image_token = None
        self._image_url = ""
