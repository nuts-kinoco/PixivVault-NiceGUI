"""Read-only author overlay using the existing gallery and image pin owner."""
import asyncio
from nicegui import ui

from .management_dialog import dismiss_focus_js, remember_focus
from ..viewer_metadata import BorrowedAuthorRead, author_browse_available, pixiv_url, read_author
from ..premium_read import (BorrowedReadUnavailable, VaultError, borrow_enabled,
                            own_read_scope, unavailable_message)
from ..request_policy import request_scope
from ..library_media_registry import PinnedLibraryImages
from ..state import GalleryState
from .card_actions import CardActions
from .card_context_menu import MenuEntry
from .gallery import GalleryView
from ..author_download import AuthorTarget
from .pixiv_action_buttons import PixivActionButtons, pixiv_actions_unavailable_reason
from .pixiv_action_request import pixiv_action_services


class _DownloadOwner:
    """Bind the existing author download controls to this overlay's lifetime."""
    target_mode = 'author'
    def __init__(self, owner):
        self.owner=owner;self.services=owner.services;self.root=owner.root
    @property
    def epoch(self):return self.owner.epoch
    @property
    def author_revision(self):return self.owner.epoch
    @property
    def author_targets(self):
        owner=self.owner
        return (AuthorTarget(owner.author_id,owner.author_name[:256],'id'),) if owner.author_id else ()
    def _valid(self):return self.owner.visible and not self.owner.closed


class _Services:
    def __init__(self, parent):
        self.parent = parent
        self._pixiv_action_services = parent
        self.artworks = ()
        self.images = parent.images

    def __getattr__(self, name):
        return getattr(self.parent, name)


class _Gallery(GalleryView):
    def _card_menu(self, art):
        if art.work_id in self.owner.unavailable_works:
            return f'author-browse-ctx-{art.work_id}', ()
        if self.owner.build_card_menu is not None:
            return self.owner.build_card_menu(art, self.owner)
        return self.owner._default_card_menu(art)

    def _card_quick_actions(self, art):
        return () if art.work_id in self.owner.unavailable_works else self.owner._quick_card_actions(art)

    def _uses_stage2(self, work_id):
        return self.owner._borrowed_read is not None or super()._uses_stage2(work_id)

    def _viewer_source_check(self, work_id):
        if self.owner._borrowed_read is not None:
            self.owner._borrowed_read.require_current()

    def _card_data(self, art, rank):
        data = super()._card_data(art, rank)
        data['open_without_image'] = art.work_id not in self.owner.unavailable_works
        return data

    def _viewer_work_ids(self):
        return tuple(wid for wid in super()._viewer_work_ids() if wid not in self.owner.unavailable_works)

    def _card_source(self, art):
        if art.work_id in self.owner.missing_previews:
            return None
        return super()._card_source(art)

    def render_gallery(self):
        super().render_gallery()
        owner = getattr(self, 'owner', None)
        if owner is not None:
            if owner.has_borrowed_more:
                self.more_button.set_visibility(True)
            self.more_button.set_enabled(owner._more_allowed(owner.epoch))

    def more(self):
        if not self.state.has_more and self.owner.has_borrowed_more:
            asyncio.create_task(self.owner.load_more())
        else:
            super().more()

    def open(self, work_id, page_no=0):
        if self.owner.closed or not self.owner.visible or not self._viewer_active or self.state.closed:
            return
        if self.owner._borrowed_read is not None:
            try:
                self.owner._borrowed_read.require_current(self.owner._borrowed_page)
            except VaultError as error:
                self.owner._show_failure(error, borrowed=True)
                return
        self.owner.open_request += 1
        request = self.owner.open_request
        provider = self.services.images
        if work_id in self.owner.unavailable_works or not provider.can_open(work_id):
            self.owner.status.set_text('この作品の画像を表示できません。')
            return
        if not self._uses_stage2(work_id) and provider.needs_metadata(work_id):
            asyncio.create_task(self.owner.open_unknown(work_id, provider, self.owner.epoch, request))
            return
        super().open(work_id, page_no)

    def close_viewer(self, *, restore_focus=True):
        if hasattr(self, 'owner'):
            self.owner.open_request += 1
        super().close_viewer(restore_focus=restore_focus)

    async def _open_author(self, event=None):
        # This gallery already belongs to the selected author.
        self.close_viewer()


class AuthorBrowseView:
    def __init__(self, services, reader, *, card_size='large', build_card_menu=None):
        self.services, self.reader = services, reader
        self._bound_live_reader = getattr(services, 'live_client', None)
        self.build_card_menu = build_card_menu
        self.proxy = _Services(services)
        self.epoch = 0
        self.open_request = 0
        self.visible = self.closed = False
        self.pin = self.author_id = None
        self.author_name = ''
        self.cache, self.pending = {}, {}
        self._rendered_author_id = self._rendered_records = None
        self._borrowed_read = self._borrowed_page = None
        self._more_epoch = None
        self._refused_epoch = None
        self._retry_borrowed = False
        self.missing_previews = set()
        self.unavailable_works = set()
        self.author_download = None
        self.saved_gallery = None
        self._shelf_mode = 'public'
        self._public_read_generation = 0
        self._card_actions = CardActions(services, self._say_action, lambda: self.visible and not self.closed)
        with ui.column().classes('pv-viewer pv-viewer-overlay hidden').props(
                'data-testid=author-browse-overlay') as self.root:
            with ui.row().classes('w-full items-center'):
                self.title = ui.label().classes('pv-view-title')
                ui.space()
                self.follow_actions = PixivActionButtons(services, prefix='author-browse')
                self.follow_actions.bookmark.set_visibility(False)
                close = ui.button(icon='close', color=None).classes('pv-hit28').props('flat dense round data-testid=author-browse-close')
                close.props['aria-label'] = '閉じる'
                with close:
                    ui.tooltip('閉じる')
                close.on('click', self.hide, js_handler=dismiss_focus_js(self.root))
            with ui.row().classes('items-center gap-2 w-full'):
                self.saved_tab = ui.button('保存済み', on_click=self._show_saved_tab).props(
                    'flat no-caps data-testid=author-tab-saved aria-pressed=false')
                self.public_tab = ui.button('公開作品', on_click=self._show_public_tab).props(
                    'flat no-caps data-testid=author-tab-public aria-pressed=true')
            self.status = ui.label().props('role=status data-testid=author-browse-status')
            self.saved_host = ui.column().classes('w-full flex-1 min-h-0 overflow-hidden').props('data-testid=author-saved-host')
            self.saved_host.set_visibility(False)
            self.retry = ui.button('再取得').props('flat data-testid=author-browse-retry')
            choice_event = f"""() => {{
                const root = document.getElementById('{self.root.html_id}');
                if (root) emit({{author: root.dataset.authorId,
                                 epoch: root.dataset.authorEpoch}});
            }}"""
            self.retry.on('click', self._retry_clicked, js_handler=choice_event)
            self.own_choice = ui.button('今回だけ自分の Cookie で開く').props(
                'flat data-testid=author-browse-own')
            self.own_choice.on('click', self._own_clicked, js_handler=choice_event)
            self.own_choice.set_visibility(False)
            if getattr(services,'author_media',None) is not None:
                from .author_media_view import AuthorMediaView
                with ui.expansion('この作者の差分ダウンロード').classes('w-full shrink-0'):
                    with ui.column().classes('w-full max-h-72 overflow-auto'):
                        self.author_download=AuthorMediaView(_DownloadOwner(self))
                self.author_download.set_active(False)
            else:
                ui.label('作者の差分ダウンロードには保存先と読取接続の設定が必要です。').classes('pv-subtitle')
            self.gallery = _Gallery(self.proxy, card_size=card_size)
            self.gallery.owner = self
        self.retry.set_visibility(False)

    def _tabs(self, mode):
        self._shelf_mode = mode
        for key, button in (('saved', self.saved_tab), ('public', self.public_tab)):
            selected = key == mode
            button.props['aria-pressed'] = 'true' if selected else 'false'
            button.classes(add='pv-library-subview-selected' if selected else '',
                           remove='' if selected else 'pv-library-subview-selected')

    def _show_saved_tab(self):
        if self.visible and not self.closed and self.author_id is not None:
            self.show_saved(self.author_id, self.author_name)

    async def _show_public_tab(self):
        if not self.visible or self.closed or self.author_id is None:
            return
        if getattr(self.services, 'live_client', None) is not self._bound_live_reader:
            self.status.set_text('接続先が変わりました。作者ページを開き直してください。')
            return
        if not author_browse_available(self.services, self.reader, self.author_id):
            self.status.set_text('公開作品の取得にはアカウントの接続が必要です。保存済みはオフラインで読めます。')
            return
        await self.show(self.author_id, self.author_name)

    def _retire_public_reads(self):
        self._public_read_generation += 1
        self.pending.clear()

    def show_saved(self, author_id, name, *, origin_viewer=None):
        if self.closed or getattr(self.services, 'closing', False):
            return
        # Changing tabs invalidates pending remote events before any local UI
        # is displayed. Saved entry never binds networking or download actions.
        self.epoch += 1
        self._retire_public_reads()
        self.author_id, self.author_name = author_id, name
        self.root.props['data-epoch'] = str(self.epoch)
        self.root.props['data-author-epoch'] = str(self.epoch)
        self.root.props['data-author-id'] = author_id
        if not self.visible:
            remember_focus(self.root, origin_viewer=origin_viewer)
        self.visible = True
        self.root.classes(remove='hidden')
        self.title.set_text(f'{name} ({author_id})')
        self._tabs('saved')
        self.follow_actions.clear()
        if self.author_download is not None:
            self.author_download.set_active(False)
        self.retry.set_visibility(False)
        self.own_choice.set_visibility(False)
        self.gallery.set_viewer_active(False)
        self.gallery.root.set_visibility(False)
        self.saved_host.set_visibility(True)
        self.status.set_text('画像作品の保存分。小説とうごイラは従来のライブラリから開けます。')
        # A ranked/recommended viewer's image pin only owns its remote catalogue.
        local_services = pixiv_action_services(self.services)
        acquire = getattr(local_services.images, 'acquire', None)
        snapshot = getattr(local_services, 'library_snapshot', None)
        if not callable(acquire) or not callable(snapshot):
            self.status.set_text('保存済み作品のライブラリが接続されていません。')
            return
        pin = None
        try:
            pin = acquire()
            works = tuple(work for work in snapshot().works if work.author_id == author_id
                          and work.work_type not in {'ugoira', 'novel'}
                          and not getattr(work.artwork, 'work_type', None) in {'ugoira', 'novel'}
                          and pin.shelf_can_open(work.work_id))
            if self.saved_gallery is None:
                from .author_saved_gallery import SavedAuthorGallery
                with self.saved_host:
                    self.saved_gallery = SavedAuthorGallery(_Services(local_services),
                        card_size=self.gallery.state.card_size, status=self.status.set_text)
            self.saved_gallery.show_author(author_id, pin, works)
            pin = None
        except (RuntimeError, ValueError, OSError):
            if self.saved_gallery is not None:
                self.saved_gallery.clear()
            self.status.set_text('保存済み作品を読み込めませんでした。')
        finally:
            if pin is not None:
                pin.close()

    async def _records(self, author_id, on_batch, *, vault, own_once):
        loop = asyncio.get_running_loop()
        generation = self._public_read_generation
        options = {}
        if callable(getattr(self.reader, 'get_user_work_batches', None)):
            options['on_batch'] = lambda batch: loop.call_soon_threadsafe(on_batch, batch)

        def check():
            if (generation != self._public_read_generation or getattr(self.services, 'closing', False)
                    or getattr(self.services, 'live_client', None) is not self._bound_live_reader
                    or getattr(self.services, 'external_vault', None) is not vault
                    or not own_once and borrow_enabled(vault)):
                raise VaultError('stale-page')

        def before_send():
            check()
            if not self.visible:
                raise VaultError('stale-page')

        def load():
            before_send()
            with (own_read_scope(vault, explicit=own_once), request_scope(
                    checkpoint=before_send, before_send=before_send, wait_for_local_read_gate=True)):
                records = read_author(self.reader, author_id, **options)
            check()
            return records

        if own_once:
            return await asyncio.to_thread(load)
        if author_id in self.cache:
            return self.cache[author_id]
        task = self.pending.get(author_id)
        if task is None:
            task = asyncio.create_task(asyncio.to_thread(load))
            self.pending[author_id] = task
        try:
            records = await asyncio.shield(task)
            check()
            if not self.closed and self.pending.get(author_id) is task:
                self.cache[author_id] = records
            return records
        finally:
            if task.done() and self.pending.get(author_id) is task:
                self.pending.pop(author_id)

    async def show(self, author_id, name, *, own_once=False, borrow_only=False, refresh=False, origin_viewer=None):
        if (self.closed or getattr(self.services, 'closing', False)
                or getattr(self.services, 'live_client', None) is not self._bound_live_reader):
            return
        self._tabs('public')
        self.saved_host.set_visibility(False)
        if self.saved_gallery is not None:
            self.saved_gallery.clear()
        vault = getattr(self.services, 'external_vault', None)
        routing_error = None
        try:
            enabled = borrow_enabled(vault)
        except VaultError as error:
            enabled, routing_error = True, error
        if borrow_only and not enabled:
            routing_error = VaultError('premium-disabled')
        borrowed = (enabled or borrow_only) and not own_once
        read = self._borrowed_read
        cached = None
        if not own_once and routing_error is None:
            if borrowed and read is not None and read.vault is vault and read.author_id == author_id:
                try:
                    read.require_current(self._borrowed_page)
                except VaultError:
                    pass
                else:
                    cached = self._rendered_records
            elif not borrowed and read is None:
                cached = self.cache.get(author_id)
        reusable = (author_id == self._rendered_author_id
                    and cached is not None and cached is self._rendered_records
                    and self.pin is not None and not self.pin.closed
                    and self.proxy.images is self.pin and not self.gallery.state.closed)
        reuse = reusable and not refresh
        retain = reusable and borrowed and refresh
        if not reuse or not self.visible:
            self.epoch += 1
            joining_read = (self.visible and not refresh and not borrowed and not own_once
                            and author_id == self.author_id and author_id in self.pending)
            if not joining_read:
                self._retire_public_reads()
        epoch = self.epoch
        self.author_id, self.author_name, self.visible = author_id, name, True
        self.follow_actions.bind(None, author_id, author_name=name,
            confirm_unknown=enabled, is_current=lambda: self._usable(epoch))
        self.root.props['data-epoch']=str(self.epoch)
        if self.author_download is not None:
            self.author_download._changed()
            self.author_download.set_active(True)
        self.root.props['data-author-id'] = author_id
        self.root.props['data-author-epoch'] = str(epoch)
        remember_focus(self.root, origin_viewer=origin_viewer)
        self.root.classes(remove='hidden')
        self.title.set_text(f'{name} ({author_id})')
        self.retry.set_visibility(False)
        self.own_choice.set_visibility(False)
        self.gallery.more_button.set_enabled(self._more_allowed(epoch))
        if reuse:
            # Keep the expanded/search state and the existing scroll/card DOM.
            # Reopening a hidden author still has a new author epoch.
            if self._refused_epoch != epoch:
                self.status.set_text('')
            self.gallery.set_viewer_active(True)
            self.gallery.root.set_visibility(True)
            return
        if not retain:
            self._rendered_author_id = self._rendered_records = None
            self._borrowed_read = self._borrowed_page = None
        self.status.set_text('作者の作品を取得しています…')
        self.gallery.set_viewer_active(False)
        self.gallery.root.set_visibility(retain)
        candidate, previous = None, self.pin
        early_prefix = ()
        receiving = True

        def start_previews(batch):
            nonlocal candidate, early_prefix
            if not receiving or early_prefix or not self._usable(epoch):
                return
            previews = tuple(record for record in batch[:self.gallery.state.page_size] if record.thumbnail)
            if not previews:
                return
            try:
                pin = self.services.acquire_ranking_images(batch[:self.gallery.state.page_size])
            except (ValueError, RuntimeError):
                return
            if not isinstance(pin, PinnedLibraryImages):
                pin.close()
                return
            candidate, early_prefix = pin, batch[:self.gallery.state.page_size]
            self.gallery.prefetch_thumbnails(pin, (record.work_id for record in previews))

        try:
            if routing_error is not None:
                raise routing_error
            if borrowed:
                read = BorrowedAuthorRead(vault, self.reader, author_id)
                page = await self._fetch_borrowed(read, epoch)
                records = page.records
            else:
                records = await self._records(author_id, start_previews, vault=vault, own_once=own_once)
                read = page = None
            receiving = False
            if not self._usable(epoch):
                return
            if candidate is None:
                candidate = self.services.acquire_ranking_images(records)
            else:
                if records[:len(early_prefix)] != early_prefix:
                    raise ValueError('author media prefix changed')
                candidate.append_author_records(records[len(early_prefix):])
            if isinstance(candidate, PinnedLibraryImages):
                candidate.reuse_list_thumbnails(previous)
            self.proxy.images = candidate
            self.missing_previews = {r.work_id for r in records if not r.thumbnail}
            self.unavailable_works = {r.work_id for r in records if getattr(r, 'unavailable', False)}
            state = GalleryState(tuple(r.as_artwork() for r in records), page_size=self.gallery.state.page_size)
            state.set_card_size(self.gallery.state.card_size)
            self.gallery.state.close()
            self.gallery.state = self.gallery._viewer_state = state
            self.gallery.search_input.set_value('')
            self._borrowed_read, self._borrowed_page = read, page
            self.gallery.render_gallery()
            self.gallery.set_viewer_active(True)
            self.gallery.root.set_visibility(True)
            self.pin, candidate = candidate, None
            self.status.set_text('')
            self._rendered_author_id, self._rendered_records = author_id, records
        except Exception as error:
            if self._usable(epoch):
                if not retain:
                    self._borrowed_read = self._borrowed_page = None
                self.proxy.images = previous or self.services.images
                self.gallery.set_viewer_active(retain)
                self._show_failure(error, borrowed=borrowed)
        finally:
            receiving = False
            if self._usable(epoch):
                self.follow_actions.refresh()
            if candidate is not None:
                self.gallery._stop_thumbnail_prefetch(candidate)
                candidate.close()
            if self.pin is not previous and previous is not None:
                previous.close()

    @property
    def has_borrowed_more(self):
        return self._borrowed_page is not None and self._borrowed_page.next_offset is not None

    def _more_allowed(self, epoch):
        # A locally loaded next page is usable even after a refused network read.
        return (self._more_epoch != epoch
                and (self._refused_epoch != epoch or self.gallery.state.has_more))

    async def _fetch_borrowed(self, read, epoch, previous=None):
        def check():
            if (not self._usable(epoch)
                    or getattr(self.services, 'external_vault', None) is not read.vault):
                raise VaultError('stale-page')

        page = await asyncio.to_thread(read.fetch, previous, checkpoint=check)
        check()
        read.require_current(page)
        return page

    async def load_more(self):
        epoch = self.epoch
        if (not self._usable(epoch) or not self.has_borrowed_more
                or self._more_epoch == epoch or self._refused_epoch == epoch):
            return
        self._more_epoch = epoch
        self.gallery.more_button.disable()
        self.retry.set_visibility(False)
        self.own_choice.set_visibility(False)
        replacement = None
        try:
            page = await self._fetch_borrowed(self._borrowed_read, epoch, self._borrowed_page)
            existing = {record.work_id for record in self._rendered_records}
            records = tuple(record for record in page.records if record.work_id not in existing)
            redactions = {record.work_id: record for record in page.records
                          if record.unavailable and record.work_id in existing
                          and record.work_id not in self.unavailable_works}
            combined = tuple(redactions.get(record.work_id, record)
                             for record in self._rendered_records) + records
            if redactions:
                replacement = self.services.acquire_ranking_images(combined)
                if isinstance(replacement, PinnedLibraryImages):
                    replacement.reuse_list_thumbnails(self.pin)
                self.proxy.images = replacement
                self.missing_previews = {record.work_id for record in combined if not record.thumbnail}
                self.unavailable_works.update(redactions)
                self.unavailable_works.update(record.work_id for record in records if record.unavailable)
                self._borrowed_page = page
                self.gallery.replace_artworks(tuple(record.as_artwork() for record in combined))
            elif records:
                append = getattr(self.pin, 'append_author_records', None)
                if append is not None and self._rendered_records:
                    append(records)
                else:
                    replacement = self.services.acquire_ranking_images(combined)
                    if isinstance(replacement, PinnedLibraryImages):
                        replacement.reuse_list_thumbnails(self.pin)
                    self.proxy.images = replacement
                self.missing_previews.update(r.work_id for r in records if not r.thumbnail)
                self.unavailable_works.update(r.work_id for r in records if r.unavailable)
                self.gallery.state.append_artworks(tuple(r.as_artwork() for r in records))
                self.gallery.state.load_more()
            self._rendered_records, self._borrowed_page = combined, page
            if not redactions:
                self.gallery.render_gallery()
            if replacement is not None:
                old, self.pin, replacement = self.pin, replacement, None
                old.close()
            self.status.set_text('')
        except Exception as error:
            if self._usable(epoch):
                self._show_failure(error, borrowed=True)
        finally:
            if replacement is not None:
                self.proxy.images = self.pin
                replacement.close()
            if self._more_epoch == epoch:
                self._more_epoch = None
            if self._usable(epoch):
                self.gallery.more_button.set_enabled(self._more_allowed(epoch))

    def _show_failure(self, error, *, borrowed):
        from ..comm_diagnostics import diagnostic_root, record_failure
        record_failure('author_list', error, root=diagnostic_root(self.services))
        from .network_stop_message import refusal_kind, refusal_message
        if refusal_kind(error) in ('stopped', 'unknown'):
            self._refused_epoch = self.epoch
            self.status.set_text(refusal_message(error))
        if self._refused_epoch == self.epoch:
            self.retry.set_visibility(False)
            self.own_choice.set_visibility(False)
            self.gallery.more_button.set_enabled(self._more_allowed(self.epoch))
            return
        code = getattr(error, 'code', None)
        self.status.set_text(unavailable_message(code, reason=getattr(error, 'reason', None))
                             or '作者の作品を取得できませんでした。再取得できます。')
        self._retry_borrowed = borrowed
        self.retry.set_text('借用で再試行' if borrowed else '再取得')
        self.retry.set_visibility(True)
        self.own_choice.set_visibility(isinstance(error, BorrowedReadUnavailable) and error.may_use_own)

    def _choice_current(self, event, button):
        # The packet belongs to the failure view at click time.
        args = event.args
        return (self._usable(self.epoch) and button.visible
                and self.author_id is not None and type(args) is dict
                and args.get('author') == self.author_id
                and args.get('epoch') == str(self.epoch))

    async def _retry_clicked(self, event):
        if self._choice_current(event, self.retry):
            await self.retry_load()

    async def _own_clicked(self, event):
        if self._choice_current(event, self.own_choice):
            await self.show(self.author_id, self.author_name, own_once=True)

    async def retry_load(self):
        if (self.visible and not self.closed
                and not getattr(self.services, 'closing', False)):
            # An explicit retry requests fresh metadata. A detached older read
            # may finish, but _records will not let it replace the new cache.
            self.cache.pop(self.author_id, None)
            await self.show(self.author_id, self.author_name, borrow_only=self._retry_borrowed, refresh=True)

    async def open_unknown(self, work_id, provider, epoch, request):
        def current():
            return (self._usable(epoch) and request == self.open_request and provider is self.pin
                    and self.gallery._viewer_active and work_id in self.gallery.cards)

        if not current():
            return
        try:
            art = await asyncio.to_thread(provider.prepare_artwork, work_id)
        except Exception:
            if current():
                self.status.set_text('作品のページ情報を取得できませんでした。')
            return
        if current():
            self.gallery.open_resolved_artwork(art)

    def _say_action(self, message: str) -> None:
        if self.visible and not self.closed:
            self.status.set_text(message)

    def _usable(self, epoch: int) -> bool:
        return (self.visible and not self.closed and self.epoch == epoch
                and not getattr(self.services, 'closing', False)
                and getattr(self.services, 'live_client', None) is self._bound_live_reader)

    async def _guarded(self, epoch: int, coroutine):
        if not self._usable(epoch):
            coroutine.close()
            return None
        return await coroutine

    async def _hide_work(self, work_id: str, title: str, epoch: int) -> bool:
        recommendations = getattr(self.services, 'recommendations', None)
        if not self._usable(epoch) or recommendations is None:
            return False

        def work():
            try:
                state = recommendations.snapshot()
            except Exception:
                state = recommendations.refresh()
            if not state.get('writable') or not self._usable(epoch):
                return False
            recommendations.hide('work', work_id, True, state['revision'])
            return True

        try:
            ok = await asyncio.to_thread(work)
        except Exception:
            if self._usable(epoch):
                self._say_action('出さないへ登録できませんでした。')
            return False
        if self._usable(epoch):
            self._say_action(
                f'「{title or work_id}」を出さないへ登録しました。' if ok
                else '出さない登録の保存先が未指定のため、変更できません。'
            )
        return ok

    async def _boost_author(self, author_id: str, author_name: str, epoch: int) -> bool:
        recommendations = getattr(self.services, 'recommendations', None)
        if not self._usable(epoch) or recommendations is None or not author_id:
            return False

        def work():
            try:
                state = recommendations.snapshot()
            except Exception:
                state = recommendations.refresh()
            if not state.get('writable') or not self._usable(epoch):
                return False
            if self._refused_epoch == epoch:
                recommendations.boost(author_id, author_name, True, state['revision'], fetch_works=False)
            else:
                recommendations.boost(author_id, author_name, True, state['revision'])
            return True

        try:
            from ..request_policy import read_operation_owner
            with read_operation_owner(lambda: self._usable(epoch)) as checkpoint:
                def apply():
                    checkpoint()
                    return work()

                ok = await asyncio.to_thread(apply)
        except Exception:
            if self._usable(epoch):
                self._say_action('もっと見るに追加できませんでした。')
            return False
        if self._usable(epoch):
            self._say_action(
                f'「{author_name or author_id}」をもっと見るに追加しました。' if ok
                else 'もっと見る登録の保存先が未指定のため、追加できません。'
            )
        return ok

    async def _hide_author(self, author_id: str, author_name: str, epoch: int) -> bool:
        recommendations = getattr(self.services, 'recommendations', None)
        if not self._usable(epoch) or recommendations is None or not author_id:
            return False

        def work():
            try:
                state = recommendations.snapshot()
            except Exception:
                state = recommendations.refresh()
            if not state.get('writable') or not self._usable(epoch):
                return False
            recommendations.hide('author', author_id, True, state['revision'])
            return True

        try:
            ok = await asyncio.to_thread(work)
        except Exception:
            if self._usable(epoch):
                self._say_action('この作者を出さないへ登録できませんでした。')
            return False
        if self._usable(epoch):
            self._say_action(
                f'「{author_name or author_id}」を出さないへ登録しました。' if ok
                else '出さない登録の保存先が未指定のため、変更できません。'
            )
        return ok

    def _quick_card_actions(self, art):
        from dataclasses import replace

        epoch = self.epoch
        render_epoch = self.gallery.grid.render_epoch
        actions = self._card_actions
        _, entries = self._default_card_menu(art)
        bookmark = replace(entries[0], key='quick-bookmark', icon='favorite_border',
                           testid='author-browse-bookmark')

        def current():
            return self._usable(epoch) and self.gallery.grid.render_epoch == render_epoch

        return (bookmark, MenuEntry('save', '保存する', 'download',
            lambda: self._guarded(epoch, actions.enqueue(art.work_id, is_current=current, wait_for_save=True)),
            enabled=actions.can_enqueue(), testid='author-browse-save'))

    def _queue_selection_current(self, art):
        generation = self._public_read_generation
        author, reader = self.author_id, self.reader
        source = self._borrowed_read
        return lambda: (not self.closed and self._public_read_generation == generation
                        and self.author_id == author and self.reader is reader
                        and self._borrowed_read is source and art.work_id not in self.unavailable_works
                        and self.gallery._card_artworks.get(art.work_id) is art)

    def _default_card_menu(self, art):
        epoch = self.epoch
        render_epoch = self.gallery.grid.render_epoch

        def current():
            return self._usable(epoch) and self.gallery.grid.render_epoch == render_epoch

        actions = self._card_actions
        recommendations = getattr(self.services, 'recommendations', None)
        author_id = art.author_id or self.author_id or ''
        author_name = art.author or self.author_name or ''
        url = pixiv_url(art.work_id)
        write_reason = (None if actions.can_write() and bool(author_id) else
                        pixiv_actions_unavailable_reason(self.services) if not actions.can_write() else
                        '作者IDが不明なため操作できません。')
        entries = [
            MenuEntry('bookmark', 'ブックマークする', 'bookmark_add',
                      lambda: self._guarded(epoch, actions.bookmark(art.work_id, author_id, author_name, is_current=current)),
                      enabled=actions.can_write() and bool(author_id),
                      disabled_reason=write_reason),
            MenuEntry('queue', 'ダウンロードキューへ積む', 'download_for_offline',
                      lambda: self._guarded(epoch, actions.enqueue(
                          art.work_id, is_current=current,
                          queue_current=self._queue_selection_current(art), source='作者ページ')),
                      enabled=actions.can_enqueue()),
            MenuEntry('hide', '出さない', 'visibility_off',
                      lambda: self._hide_work(art.work_id, art.title, epoch),
                      enabled=recommendations is not None),
            MenuEntry('boost', 'この作者をもっと見る', 'person_add_alt',
                      lambda: self._boost_author(author_id, author_name, epoch),
                      enabled=recommendations is not None and bool(author_id)),
            MenuEntry('hide-author', 'この作者を出さない', 'person_off',
                      lambda: self._hide_author(author_id, author_name, epoch),
                      enabled=recommendations is not None and bool(author_id)),
            MenuEntry('follow', 'pixivでフォローする', 'person_add_alt_1',
                      lambda: self._guarded(epoch, actions.follow(author_id, author_name, is_current=current)),
                      enabled=actions.can_write() and bool(author_id),
                      disabled_reason=write_reason),
            MenuEntry('pixiv', 'pixivで作品ページを開く', 'open_in_new', href=url, enabled=url is not None),
        ]
        return f'author-browse-ctx-{art.work_id}', entries

    def hide(self):
        self.epoch += 1
        self.root.props['data-epoch']=str(self.epoch)
        self.root.props['data-author-epoch'] = str(self.epoch)
        self.visible = False
        self.follow_actions.clear()
        if self.author_download is not None:self.author_download.set_active(False)
        self.gallery.set_viewer_active(False)
        if self.saved_gallery is not None:
            self.saved_gallery.clear()
        self.root.classes(add='hidden')

    def close(self):
        if self.closed:
            return
        self.hide()
        self.closed = True
        self._retire_public_reads()
        self.follow_actions.close()
        if self.author_download is not None:self.author_download.close()
        self.gallery.close()
        if self.saved_gallery is not None:
            self.saved_gallery.close()
        if self.pin is not None:
            self.pin.close()
            self.pin = None
