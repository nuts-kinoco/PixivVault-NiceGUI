"""Offline author work shelf sharing the existing gallery, reader and cache."""
import asyncio
import sqlite3
from logging import getLogger

from ..author_shelf import ShelfReadingPosition, shelf_neighbors
from ..library_media_registry import PinnedLibraryImages
from ..preferences import PreferencesError
from ..state import GalleryState
from .card_context_menu import MenuEntry
from .gallery import GalleryView


class SavedAuthorGallery(GalleryView):
    def __init__(self, services, *, card_size, status):
        self.source = services
        self.author_id = None
        self.local_pin = None
        self.status = status
        self.positions = {}
        self._resume_markers_dirty = False
        self._position_save_job = None
        self._resume_epoch = 0
        self._page_step = 1
        self._last_turn = None
        self._reopen_turn = None
        self._lookahead = None
        self._lookahead_pending = None
        self._request_media_receipt = None
        self._parked_media_receipt = None
        super().__init__(services, card_size=card_size)
        self.root.props('data-testid=author-saved-works')
        self.set_viewer_active(False)

    def _build_viewer(self):
        super()._build_viewer()
        self.viewer_image.props['local_preload'] = True
        self.viewer.root.on('pv-list-painted', lambda event: self._refresh_resume_markers(event.args),
                            js_handler='event => emit(event.detail)')

    def show_author(self, author_id, pin, works):
        if isinstance(pin, PinnedLibraryImages):
            pin.reuse_list_thumbnails(self.local_pin)
        self.clear()
        self.author_id = author_id
        self.local_pin = self.services.images = pin
        preferences = getattr(self.source, 'preferences', None)
        read = getattr(preferences, 'author_reading_positions', None)
        if callable(read):
            try:
                self.positions = read(author_id)
            except (OSError, ValueError, sqlite3.Error, PreferencesError):
                self.status('読書位置を読み込めませんでした。作品は最初から開けます。')
        old = self.state
        state = GalleryState(tuple(work.artwork for work in works), page_size=old.page_size)
        state.set_card_size(old.card_size)
        state.generation = old.generation + 1
        old.close()
        self.state = self._viewer_state = state
        self.search_input.set_value('')
        self.render_gallery()
        self.set_viewer_active(True)
        self.root.set_visibility(True)

    def clear(self):
        self._last_turn = None
        self._reopen_turn = None
        self._resume_epoch += 1
        self._lookahead_pending = None
        self.set_viewer_active(False)
        self.root.set_visibility(False)
        self.author_id = None
        self.positions = {}
        self._resume_markers_dirty = False
        if self.local_pin is not None:
            pin, self.local_pin = self.local_pin, None
            pin.close()

    def close_viewer(self, *, restore_focus=True):
        self._resume_epoch += 1
        self._lookahead_pending = None
        previous = self._parked_media_receipt
        self._parked_media_receipt = None
        receipt = self._request_media_receipt
        self._request_media_receipt = None
        can_park = (restore_focus and receipt is not None
                    and self._decoded_generation == self._request_serial
                    and receipt[2][1] == 0 and self._decoded_identity == receipt[2]
                    and self._decoded_quality == 'view'
                    and self._bound(receipt[0], receipt[1]))
        if can_park:
            self._parked_media_receipt = receipt
            super().close_viewer(restore_focus=restore_focus, park_decoded=True)
        else:
            # A shelf/context close can come after the viewer was already
            # closed. Explicitly release its remaining hidden frame.
            super().close_viewer(restore_focus=restore_focus)
            if previous is not None:
                self.viewer_image.set_source('')
        self._refresh_resume_markers_after_paint()

    def _refresh_resume_markers_after_paint(self):
        if not self._resume_markers_dirty or self.state.viewer_open or not self._viewer_active:
            return
        epoch = self._resume_epoch
        if not self.client._response_built:
            self._refresh_resume_markers(epoch)
            return
        self.viewer.page.after_state(f"""requestAnimationFrame(() => requestAnimationFrame(() => {{
            const viewer = document.getElementById('{self.viewer.root.html_id}');
            if (viewer?.getAttribute('aria-hidden') === 'true')
                viewer.dispatchEvent(new CustomEvent('pv-list-painted', {{detail: {epoch}}}));
        }}))""")

    def _refresh_resume_markers(self, epoch):
        if (epoch == self._resume_epoch and self._resume_markers_dirty and self.local_pin is not None
                and self._viewer_active and not self.state.viewer_open):
            self._resume_markers_dirty = False
            self.render_gallery()

    def request_image(self, *, use_preload=False):
        state, pin = self.state, self.local_pin
        art = state.selected_artwork
        receipt = None
        bound = self._bound(state, pin)
        if bound and art is not None:
            selection = art.work_id, state.selected_page
            try:
                descriptor = pin.shelf_source_page(*selection)
                if descriptor is not None:
                    receipt = (state, pin, selection, descriptor)
            except (OSError, RuntimeError, ValueError):
                pass  # Normal media display remains the fallback.
        parked = self._parked_media_receipt
        use_parked = (self._quality == 'view' and receipt is not None and parked is not None
                      and receipt[0] is parked[0] and receipt[1] is parked[1]
                      and receipt[2:] == parked[2:])
        self._parked_media_receipt = None
        self._request_media_receipt = receipt
        super().request_image(use_preload=bound and (use_preload or use_parked or
                                                     (parked is None and self._page_step < 0)))

    def _viewer_image_url(self, provider, work_id, page_no):
        url = provider.url(work_id, page_no, self._quality)
        receipt = self._request_media_receipt
        return self._shelf_media_url(url, receipt[3]) if receipt is not None else url

    def _local_view_provider(self, provider, work):
        # This shelf owns a separate reading-position receipt and reopen cache.
        return False

    def _has_shelf_renderer(self):
        return True

    def _spread_image_url(self, provider, work, page):
        pin = self.local_pin
        if not self._bound(self.state, pin):
            raise ValueError('saved gallery changed')
        receipt = pin.shelf_source_page(work, page)
        if receipt is None:
            raise ValueError('saved page has no matching media receipt')
        return self._shelf_media_url(provider.url(work, page, 'view'), receipt)

    @staticmethod
    def _shelf_media_url(url, descriptor):
        return f'{url}&shelf_media={descriptor[1]}'

    def _card_data(self, art, rank):
        data = super()._card_data(art, rank)
        data['rank'] = f'{art.page_count}ページ'
        if art.work_id in self.positions:
            data['rank'] += ' · 続きあり'
        return data

    def _card_menu(self, art):
        key = art.work_id
        state, pin = self.state, self.local_pin
        entries = (
            MenuEntry('shelf-resume', '続きから読む', on_click=lambda: self.resume(key, state, pin),
                      enabled=key in self.positions),
            MenuEntry('shelf-first', '最初から読む', on_click=lambda: self.open_bound(key, state, pin)),
        )
        return f'author-saved-{key}', entries

    def _card_quick_actions(self, art):
        if art.work_id not in self.positions:
            return ()
        return (self._card_menu(art)[1][0],)

    def _card_source(self, art):
        # The shelf is restricted to locally readable still images. No remote
        # thumbnail queue is registered, including for mixed online listings.
        return self.local_pin.url(art.work_id, 0, 'thumb') if self.local_pin else None

    def prefetch_thumbnails(self, pin, work_ids):
        pass

    def _viewer_reader(self):
        return None

    def _uses_stage2(self, work_id):
        return False

    async def _open_author(self, event=None):
        self.close_viewer()

    def _prefetch_next_view_page(self, *, before_decode=False):
        if (not before_decode or not self._local_preload_enabled()
                or self._quality != 'view' or not self.viewer.client.has_socket_connection):
            return
        state, pin = self.state, self.local_pin
        if not self._bound(state, pin):
            return
        art = state.selected_artwork
        work, page = art.work_id, state.selected_page
        if self._decoded_identity == (work, page):
            return  # The same-page quality transition already uses both visual frames.
        preferred, alternate, alternate_step = self._renderer_neighbors(work, page, art.page_count)

        def cached_source(target):
            if target is None:
                return ''
            try:
                if pin.warm_shelf_page(*target, lambda: self._bound(state, pin), cached_only=True):
                    return self._shelf_preload_url(pin, *target)
            except (OSError, ValueError, RuntimeError):
                pass
            return ''

        source, alternate_source = cached_source(preferred), cached_source(alternate)
        if source or alternate_source:
            self.viewer_image.set_preload_source(source, alternate_source=alternate_source,
                                                 alternate_step=alternate_step,
                                                 local_sources=tuple(filter(None, (source, alternate_source))))

    def _renderer_neighbors(self, work, page, count):
        direction = self._page_step
        if self._reopen_turn is not None and self._reopen_turn[:2] == (work, page):
            direction = self._reopen_turn[2]
        ahead, behind = page + direction, page - direction
        previous = (work, behind) if 0 <= behind < count else None
        if 0 <= ahead < count:
            return (work, ahead), previous, -direction if previous else direction
        return previous, None, direction

    def _local_preload_enabled(self):
        return self._spread_settings['viewer_local_preload'] == '1'

    def _shelf_preload_url(self, pin, work, page):
        return pin.shelf_view_url(work, page, verified_only=True)

    def _bound(self, state, pin):
        return (self._viewer_active and self.state is state and self.local_pin is pin
                and pin is not None and pin.shelf_is_current())

    def open_bound(self, work_id, state, pin):
        if self._bound(state, pin):
            self.open(work_id, 0)

    def open(self, work_id, page_no=0):
        self._resume_epoch += 1
        self._page_step = 1
        if not self._bound(self.state, self.local_pin):
            self.status('保存先が更新されました。「保存済み」を開き直してください。')
            return
        self._reopen_turn = self._last_turn
        super().open(work_id, page_no)

    def move_page(self, delta):
        state = self.state
        page, work = state.selected_page, state.selected_artwork
        previous_step = self._page_step
        identity = (work.work_id, page) if work is not None else None
        confirmed = (identity is not None and self._decoded_identity == identity
                     and self._decoded_generation == self._request_serial)
        if delta:
            self._page_step = -1 if delta < 0 else 1
        super().move_page(delta)
        if state.selected_page == page:
            self._page_step = previous_step
            return
        if self._reopen_turn is not None and self._reopen_turn[:2] == identity:
            self._reopen_turn = None
        if not confirmed or abs(state.selected_page - page) != 1:
            return
        # Only an interior turn needs a choice between two cached neighbors.
        # Remember the last such choice within this shelf, without retaining media.
        if 0 < page < work.page_count - 1 and previous_step != self._page_step:
            self._last_turn = (work.work_id, page, self._page_step)
        elif self._last_turn == (work.work_id, page, -self._page_step):
            self._last_turn = None

    async def resume(self, work_id, state, pin):
        if not self._bound(state, pin):
            return
        position = self.positions.get(work_id)
        if position is None:
            self.open(work_id, 0)
            return
        self._resume_epoch += 1
        stamp = self._resume_epoch

        def find():
            page = pin.shelf_visible_page(work_id, position.source_page)
            if page is None:
                return None
            if position.identity.startswith('content-v1:'):
                descriptor = pin.shelf_reading_page(work_id, page, load=True,
                                                    match_identity=position.identity)
            else:
                descriptor = pin.shelf_source_page(work_id, page)
            return page if descriptor == (position.source_page, position.identity) else None

        try:
            page = await asyncio.to_thread(find)
        except (OSError, ValueError, RuntimeError):
            page = None
        if not self._bound(state, pin) or stamp != self._resume_epoch:
            return
        if page is None:
            self.status('保存物が変わったため、最初のページを表示します。')
        self.open(work_id, page if page is not None else 0)

    def _image_loaded(self, event):
        if self.local_pin is not None and not self.local_pin.shelf_is_current():
            self.close_viewer()
            self.status('保存先が更新されました。「保存済み」を開き直してください。')
            return
        previous = self._decoded_generation
        super()._image_loaded(event)
        pin, state = self.local_pin, self.state
        if not self._bound(state, pin) or previous == self._decoded_generation:
            return
        serial = self._decoded_generation
        identity = self._decoded_identity
        if identity is None:
            return
        wid, page = identity
        # A confirmed reading position belongs to the displayed page, even
        # if the viewer closes before the speculative worker gets to run.
        try:
            receipt = self._request_media_receipt
            if receipt is not None and receipt[0] is state and receipt[1] is pin and receipt[2] == identity:
                portable = pin.shelf_reading_page(wid, page, expected=receipt[3])
                position = ShelfReadingPosition(*(portable or receipt[3]))
                if self.positions.get(wid) != position:
                    prefs = getattr(self.source, 'preferences', None)
                    write = getattr(prefs, 'queue_author_reading_position', None)
                    if callable(write):
                        job = write(self.author_id, wid, position)
                        if job is None:
                            raise PreferencesError('reading position store closing')
                        if job is not self._position_save_job:
                            self._position_save_job = job
                            asyncio.create_task(self._notice_position_save_failure(job, prefs))
                    self._resume_markers_dirty |= wid not in self.positions
                    self.positions[wid] = position
        except (OSError, ValueError, RuntimeError, sqlite3.Error, PreferencesError):
            self.status('このページの読書位置を保存できませんでした。')
        if not self._local_preload_enabled() or self._quality != 'view':
            return
        page_counts = {a.work_id: a.page_count for a in state.visible_items}
        candidates = shelf_neighbors(wid, page, page_counts,
                                     self._viewer_work_ids())
        renderer_page, alternate_page, alternate_step = self._renderer_neighbors(wid, page, page_counts[wid])
        if renderer_page in candidates:
            candidates = (renderer_page, *(item for item in candidates if item != renderer_page))
        group = self._spread_group()
        if len(group) == 2:
            next_page = group[-1] + 1 if self._page_step > 0 else group[0] - 1
            priority = tuple((wid, n) for n in self._spread_group(next_page)) if 0 <= next_page < page_counts[wid] else ()
            candidates = (*priority, *(item for item in candidates if item not in priority
                                       and (item[0] != wid or item[1] not in group)))
        self._lookahead_pending = (state, pin, serial, renderer_page, alternate_page, alternate_step, candidates)
        if self._lookahead is None:
            self._lookahead = asyncio.create_task(self._service_confirmed_pages())

    async def _notice_position_save_failure(self, job, prefs):
        try:
            await asyncio.shield(asyncio.wrap_future(job))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            getLogger(__name__).warning('Reading position write failed (%s)', type(error).__name__)
            state, pin = self.state, self.local_pin
            if self._bound(state, pin) and not self.client.is_deleted:
                optimistic = self.positions.copy()
                try:
                    saved = await asyncio.to_thread(prefs.author_reading_positions, self.author_id)
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    saved = {}
                if self._bound(state, pin) and not self.client.is_deleted:
                    for work, position in optimistic.items():
                        if self.positions.get(work) is not position:
                            continue  # A more recent page owns this entry.
                        if work in saved:
                            self.positions[work] = saved[work]
                        else:
                            del self.positions[work]
                            self._resume_markers_dirty = True
                    self._refresh_resume_markers_after_paint()
                    self.status('このページの読書位置を保存できませんでした。')
        finally:
            if self._position_save_job is job:
                self._position_save_job = None

    async def _service_confirmed_pages(self):
        try:
            while self._lookahead_pending is not None:
                job, self._lookahead_pending = self._lookahead_pending, None
                state, pin, serial, renderer_page, alternate_page, alternate_step, candidates = job
                preload_source = self.viewer_image.props['preload_src']
                alternate_source = self.viewer_image.props['alternate_preload_src']
                sources = {}

                def current():
                    return (self._local_preload_enabled() and self._bound(state, pin) and state.viewer_open
                            and serial == self._request_serial)

                for target, index in candidates:
                    if not current():
                        break
                    try:
                        warmed = await asyncio.to_thread(pin.warm_shelf_page, target, index, current)
                        if (warmed and current() and self._quality == 'view'
                                and self.viewer.client.has_socket_connection):
                            source = self._shelf_preload_url(pin, target, index)
                            if (target, index) == renderer_page:
                                preload_source = source
                            elif (target, index) == alternate_page:
                                alternate_source = source
                            if source:
                                sources[target, index] = source
                    except (OSError, ValueError, RuntimeError):
                        continue  # Speculative failure never interrupts the foreground.
                if current() and sources:
                    self.viewer_image.set_preload_source(preload_source, alternate_source=alternate_source,
                                                         alternate_step=alternate_step,
                                                         local_sources=sources.values())
        finally:
            self._lookahead = None

    def close(self):
        self.clear()
        super().close()
