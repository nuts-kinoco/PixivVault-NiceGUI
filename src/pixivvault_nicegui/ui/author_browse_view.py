"""Read-only author overlay using the existing gallery and image pin owner."""
import asyncio
from nicegui import ui

from .management_dialog import dismiss_focus_js, remember_focus
from ..viewer_metadata import pixiv_url, read_author
from ..state import GalleryState
from .card_actions import CardActions
from .card_context_menu import MenuEntry
from .gallery import GalleryView
from ..author_download import AuthorTarget
from .pixiv_action_buttons import PixivActionButtons, pixiv_actions_unavailable_reason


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
        if self.owner.build_card_menu is not None:
            return self.owner.build_card_menu(art, self.owner)
        return self.owner._default_card_menu(art)

    def _card_quick_actions(self, art):
        return self.owner._quick_card_actions(art)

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

    def open(self, work_id, page_no=0):
        if self.owner.closed or not self.owner.visible or not self._viewer_active or self.state.closed:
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
        self.missing_previews = set()
        self.unavailable_works = set()
        self.author_download = None
        self._card_actions = CardActions(services, self._say_action, lambda: self.visible and not self.closed)
        with ui.column().classes('pv-viewer pv-viewer-overlay hidden').props(
                'data-testid=author-browse-overlay') as self.root:
            with ui.row().classes('w-full items-center'):
                self.title = ui.label().classes('pv-view-title')
                ui.space()
                self.follow_actions = PixivActionButtons(services, prefix='author-browse')
                self.follow_actions.bookmark.set_visibility(False)
                close = ui.button('閉じる').props('flat data-testid=author-browse-close')
                close.on('click', self.hide, js_handler=dismiss_focus_js(self.root))
            self.status = ui.label().props('role=status data-testid=author-browse-status')
            self.retry = ui.button('再取得').props('flat data-testid=author-browse-retry')
            self.retry.on('click', self._retry_clicked, js_handler=f"""() => {{
                const root = document.getElementById('{self.root.html_id}');
                if (root) emit({{author: root.dataset.authorId,
                                 epoch: root.dataset.authorEpoch}});
            }}""")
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

    async def _records(self, author_id, on_batch):
        if author_id in self.cache:
            return self.cache[author_id]
        task = self.pending.get(author_id)
        if task is None:
            loop = asyncio.get_running_loop()
            options = {}
            if callable(getattr(self.reader, 'get_user_work_batches', None)):
                options['on_batch'] = lambda batch: loop.call_soon_threadsafe(on_batch, batch)
            task = asyncio.create_task(asyncio.to_thread(read_author, self.reader, author_id, **options))
            self.pending[author_id] = task
        try:
            records = await asyncio.shield(task)
            if not self.closed and self.pending.get(author_id) is task:
                self.cache[author_id] = records
            return records
        finally:
            if task.done() and self.pending.get(author_id) is task:
                self.pending.pop(author_id)

    async def show(self, author_id, name):
        if (self.closed or getattr(self.services, 'closing', False)
                or getattr(self.services, 'live_client', None) is not self._bound_live_reader):
            return
        cached = self.cache.get(author_id)
        reuse = (author_id == self._rendered_author_id
                 and cached is not None and cached is self._rendered_records
                 and self.pin is not None and not self.pin.closed
                 and self.proxy.images is self.pin and not self.gallery.state.closed)
        if not reuse or not self.visible:
            self.epoch += 1
        epoch = self.epoch
        self.author_id, self.author_name, self.visible = author_id, name, True
        self.follow_actions.bind(None, author_id, author_name=name,
            is_current=lambda: self._usable(epoch))
        self.root.props['data-epoch']=str(self.epoch)
        if self.author_download is not None:
            self.author_download._changed()
            self.author_download.set_active(True)
        self.root.props['data-author-id'] = author_id
        self.root.props['data-author-epoch'] = str(epoch)
        remember_focus(self.root)
        self.root.classes(remove='hidden')
        self.title.set_text(f'{name} ({author_id})')
        self.retry.set_visibility(False)
        if reuse:
            # Keep the expanded/search state and the existing scroll/card DOM.
            # Reopening a hidden author still has a new author epoch.
            self.status.set_text('')
            self.gallery.set_viewer_active(True)
            self.gallery.root.set_visibility(True)
            return
        self._rendered_author_id = self._rendered_records = None
        self.status.set_text('作者の作品を取得しています…')
        self.gallery.set_viewer_active(False)
        self.gallery.root.set_visibility(False)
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
            from ..library_media_registry import PinnedLibraryImages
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
            records = await self._records(author_id, start_previews)
            receiving = False
            if not self._usable(epoch):
                return
            if candidate is None:
                candidate = self.services.acquire_ranking_images(records)
            else:
                if records[:len(early_prefix)] != early_prefix:
                    raise ValueError('author media prefix changed')
                candidate.append_author_records(records[len(early_prefix):])
            self.proxy.images = candidate
            self.missing_previews = {r.work_id for r in records if not r.thumbnail}
            self.unavailable_works = {r.work_id for r in records if getattr(r, 'unavailable', False)}
            state = GalleryState(tuple(r.as_artwork() for r in records), page_size=self.gallery.state.page_size)
            state.set_card_size(self.gallery.state.card_size)
            self.gallery.state.close()
            self.gallery.state = self.gallery._viewer_state = state
            self.gallery.search_input.set_value('')
            self.gallery.render_gallery()
            self.gallery.set_viewer_active(True)
            self.gallery.root.set_visibility(True)
            self.pin, candidate = candidate, None
            self.status.set_text('')
            self._rendered_author_id, self._rendered_records = author_id, records
        except Exception:
            if self._usable(epoch):
                self.proxy.images = previous or self.services.images
                self.gallery.set_viewer_active(False)
                self.status.set_text('作者の作品を取得できませんでした。再取得できます。')
                self.retry.set_visibility(True)
        finally:
            receiving = False
            if self._usable(epoch):
                self.follow_actions.refresh()
            if candidate is not None:
                self.gallery._stop_thumbnail_prefetch(candidate)
                candidate.close()
            if self.pin is not previous and previous is not None:
                previous.close()

    async def _retry_clicked(self, event):
        # The packet belongs to the failure view at click time. A delayed
        # button event must never evict a different/newer author's cache.
        args = event.args
        if (self.closed or not self.visible or not self.retry.visible
                or getattr(self.services, 'closing', False)
                or self.author_id is None or type(args) is not dict
                or args.get('author') != self.author_id
                or args.get('epoch') != str(self.epoch)):
            return
        await self.retry_load()

    async def retry_load(self):
        if (self.visible and not self.closed
                and not getattr(self.services, 'closing', False)):
            # An explicit retry requests fresh metadata. A detached older read
            # may finish, but _records will not let it replace the new cache.
            self.cache.pop(self.author_id, None)
            self.pending.pop(self.author_id, None)
            await self.show(self.author_id, self.author_name)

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
            recommendations.boost(author_id, author_name, True, state['revision'])
            return True

        try:
            ok = await asyncio.to_thread(work)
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
                      lambda: self._guarded(epoch, actions.enqueue(art.work_id, is_current=current)),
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
        self.root.classes(add='hidden')

    def close(self):
        if self.closed:
            return
        self.hide()
        self.closed = True
        self.follow_actions.close()
        if self.author_download is not None:self.author_download.close()
        self.gallery.close()
        if self.pin is not None:
            self.pin.close()
            self.pin = None
