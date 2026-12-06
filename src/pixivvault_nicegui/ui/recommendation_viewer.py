"""Recommendation selection over the shared ArtworkViewer/controller."""
from __future__ import annotations

import asyncio
from inspect import isawaitable

from ..state import GalleryState
from .viewer_controller import ViewerController


class _ViewerServices:
    def __init__(self, services):
        self.parent = self._pixiv_action_services = services
        self.images = getattr(services, 'images', None)

    def __getattr__(self, name):
        return getattr(self.parent, name)


class RecommendationViewer(ViewerController):
    def __init__(self, services, host, *, on_close, on_hidden=None, on_author=None,
                 test_id='recommend-viewer'):
        self._on_selection_close = on_close
        self._on_hidden = on_hidden
        self._on_author = on_author
        self.selection = None
        self.closed = False
        self._work_ids: tuple[str, ...] = ()
        self._on_select_work = None
        self._nav_serial = 0
        self._first_image_source = None
        self._init_viewer(_ViewerServices(services), GalleryState(()), host,
                          test_id=test_id, image_test_id='recommend-viewer-image')
        self.set_viewer_active(False)

    def show(self, selection, *, card_size, work_ids=None, on_select_work=None,
             source_check=None, view_observer=None, first_image_source=None):
        if self.closed or selection.closed:
            raise RuntimeError('recommendation viewer closed')
        # Do not call the public close callback while adopting this request.
        super().close_viewer(restore_focus=False)
        if self.selection is not None:
            self.selection.close()
        old = self._viewer_state
        state = GalleryState((selection.artwork,))
        state.set_card_size(card_size)
        state.generation = old.generation + 1
        old.close()
        self._viewer_state = state
        self._image_provider = selection.images
        self._viewer_source_check = source_check
        self._viewer_image_observer = view_observer
        self.selection = selection
        self._work_ids = tuple(dict.fromkeys(str(w) for w in (work_ids or ()) if w))
        self._on_select_work = on_select_work
        self._nav_serial += 1
        self.set_viewer_active(True)
        self._first_image_source = first_image_source
        try:
            super().open(selection.artwork.work_id)
        finally:
            self._first_image_source = None

    def _viewer_image_url(self, provider, work_id, page_no):
        if self._first_image_source is not None:
            return self._first_image_source
        return super()._viewer_image_url(provider, work_id, page_no)

    def has_selection(self, work_id, work_ids) -> bool:
        return (not self._stage2_failure and self.selection is not None and not self.selection.closed
                and self._viewer_state.selected_id == work_id and self._work_ids == work_ids)

    def _prefetch_next_view_page(self, *, before_decode=False):
        super()._prefetch_next_view_page(before_decode=before_decode)
        selection = self.selection
        if (before_decode or selection is None or not selection.deferred_view_pages
                or self._stage2_pin is not None or not self.viewer.client.has_socket_connection):
            return
        selection.deferred_view_pages = False
        work_id = selection.artwork.work_id
        pin = selection.images

        def current():
            return (self.selection is selection and not selection.closed and not pin.closed
                    and self._viewer_active and self._viewer_state.viewer_open
                    and not getattr(self.services, 'closing', False))

        def check():
            if not current():
                raise RuntimeError('viewer selection changed')

        def prepare():
            from ..request_policy import request_scope
            with request_scope(checkpoint=check, allow_retry=False):
                check()
                pin.prepare_view_pages(work_id)

        async def warm():
            try:
                await asyncio.to_thread(prepare)
            except Exception:
                return  # Manual page navigation retains its normal retry path.
            if current():
                super(RecommendationViewer, self)._prefetch_next_view_page()

        asyncio.create_task(warm())

    def _sync_work_navigation(self) -> None:
        art = self._viewer_state.selected_artwork
        if (self._work_ids and self._on_select_work is not None
                and art is not None and art.work_id in self._work_ids):
            index = self._work_ids.index(art.work_id)
            visible = len(self._work_ids) > 1
            self.viewer.set_work_navigation(
                visible=visible,
                has_previous=bool(visible and index > 0),
                has_next=bool(visible and index + 1 < len(self._work_ids)),
            )
            return
        super()._sync_work_navigation()

    def move_work(self, delta: int) -> None:
        if not self._viewer_active or self.closed or self._viewer_state.closed:
            return
        art = self._viewer_state.selected_artwork
        if (self._work_ids and self._on_select_work is not None
                and art is not None and art.work_id in self._work_ids):
            index = self._work_ids.index(art.work_id)
            target = index + delta
            if not 0 <= target < len(self._work_ids) or target == index:
                return
            target_id = self._work_ids[target]
            callback = self._on_select_work
            self._nav_serial += 1
            serial = self._nav_serial

            async def select():
                if serial != self._nav_serial:
                    return
                result = callback(target_id)
                if isawaitable(result):
                    await result

            asyncio.create_task(select())
            return
        super().move_work(delta)

    async def _open_author(self, event=None):
        if self._on_author is None:
            await super()._open_author(event)
            return
        state = self._viewer_state
        art = state.selected_artwork
        if art is None or not art.author_id or state.closed or not self._viewer_active:
            return
        self.close_viewer(restore_focus=False)
        await self._on_author(art.author_id, art.author)

    def _after_viewer_hide(self, art, hidden):
        if self._on_hidden is not None:self._on_hidden(art.work_id)

    def close_viewer(self, *, restore_focus=True):
        self._work_ids = ()
        self._on_select_work = None
        self._nav_serial += 1
        self._on_selection_close()
        super().close_viewer(restore_focus=restore_focus)
        if self.selection is not None:
            self.selection.close()
            self.selection = None

    def close(self):
        if self.closed:
            return
        self.close_viewer(restore_focus=False)
        self._close_viewer_controller()
        self.closed = True
