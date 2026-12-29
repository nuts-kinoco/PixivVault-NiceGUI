"""One illustration view owns its partial-page scan, image pin and cancellation."""

from __future__ import annotations

import asyncio
from threading import Event

from .view_lifetime import save_generation_retired


class PartialLibraryScope:
    def __init__(self, view):
        self.view = view
        self.enabled = False
        self.signal = None
        self.key = None
        self.index = None
        self.adopted = False
        self.raw_snapshot = None
        self.history_cache = []
        self.pending = None
        self.task = None
        self.recheck = False
        self.return_detail = None
        self.return_busy = False

    def _detail_owner(self):
        v, s = self.view, self.view.services
        return (id(s.managed_downloads), id(getattr(s, "_native_saved_artworks", None)),
                v.state.selected_author_id)

    def _set_return_busy(self, value):
        if self.return_busy != value:
            self.return_busy = value
            if not self.view.closed:
                if value:
                    self.view.root.props("inert aria-busy=true")
                else:
                    self.view.root.props(remove="inert aria-busy")

    def _finish_return(self):
        self.return_detail = None
        self._set_return_busy(False)

    def available(self):
        v = self.view
        return (
            self.enabled
            and v.active
            and not v.closed
            and v.subview == "downloaded"
            and v.search_scope == "library"
            and not save_generation_retired(v.services)
            and callable(getattr(v.services, "read_partial_library", None))
        )

    def discard(self):
        if self.signal:
            self.signal.set()
        self.signal = self.key = None
        if self.pending:
            self.pending[1][1].close()
            self.pending = None

    def drop_pin(self):
        if not self.adopted:
            return
        self.adopted = False
        self.raw_snapshot = None
        self.history_cache.clear()
        v = self.view
        if not v.closed:
            old = v._image_provider
            try:
                if not getattr(v.services, "closing", False):
                    v._image_provider = v.services.acquire_library_images()
            finally:
                old.close()
                v._rendered_source = None

    def enable(self, active):
        v = self.view
        if not active and not v.active and self.adopted and not save_generation_retired(v.services):
            selected = v.state.selected_author
            # Keep navigation only, never the old private reader. The active
            # shared snapshot cannot answer whether a partial-only author survives.
            if selected is not None and not any(
                v.services.library.work_for_id(w.work_id) for w in selected.works
            ):
                self.return_detail = self._detail_owner()
        self.enabled = bool(active)
        if not self.available():
            self._set_return_busy(False)
            if v.active or v.closed or save_generation_retired(v.services):
                self.return_detail = None
            self.recheck = False
            self.discard()
            if getattr(self.view.services, "closing", False) or save_generation_retired(
                self.view.services
            ):
                self.index = None
            self.drop_pin()
            return
        if self.return_detail is not None and self.return_detail != self._detail_owner():
            self._finish_return()
        self.refresh()
        if self.return_detail is not None:
            if self.task is not None and not self.task.done() and (self.signal is not None or self.recheck):
                self._set_return_busy(True)
            else:
                self._finish_return()

    def displayed_snapshot(self):
        if self.adopted and self.raw_snapshot is not None:
            return self.view.services.library_snapshot(
                base=self.raw_snapshot, history_cache=self.history_cache
            )
        return self.view.services.library_snapshot()

    def changed(self):
        s = self.view.services
        return (
            self.key is None
            or not s.images.shelf_is_current(self.key[0])
            or self.key[1] != id(s.library)
            or self.key[2] != id(s.managed_downloads)
            or self.key[3] != s.managed_library_revision
            or self.key[-1] != getattr(s, "_partial_page_revision", 0)
        )

    def _key(self, base, snapshot):
        s = self.view.services
        return (
            base.token,
            id(snapshot),
            id(s.managed_downloads),
            s.managed_library_revision,
            getattr(s, "_partial_page_revision", 0),
        )

    def refresh(self):
        if not self.available():
            self.recheck = False
            self.discard()
            return
        s = self.view.services
        if s.managed_downloads is None and getattr(s, "_native_saved_artworks", None) is None:
            self.discard()
            self.index = None
            if self.adopted:
                self.drop_pin()
                self.view.reload(preserve=True, after_viewer=True, refresh_bookmark_view=False)
            return
        base = None
        try:
            base = s.acquire_library_images()
            snapshot = s.library
        except (OSError, RuntimeError, ValueError):
            if base is not None:
                base.close()
            self._finish_return()
            return
        key = self._key(base, snapshot)
        if key == self.key:
            base.close()
            return
        if self.task is not None and not self.task.done():
            # At most one worker reads a source at once. On completion acquire
            # the latest generation, not each successive intermediate request.
            self.recheck = True
            self.key = None
            if self.signal:
                self.signal.set()
            base.close()
            return
        self.discard()
        self.key, self.signal = key, Event()
        stop = self.signal
        # Each generation has its own mutable worker cache. Superseded workers
        # can finish their current read without modifying an active generation.
        from ..viewer_page_catalog import ViewerPageIndex

        index = ViewerPageIndex()
        if self.index is not None:
            index.entries = self.index.entries.copy()
        try:
            self.task = asyncio.get_running_loop().create_task(
                self._run(base, snapshot, index, key, stop)
            )
        except RuntimeError:
            base.close()
            self.discard()

    async def _run(self, base, snapshot, index, key, stop):
        s = self.view.services
        projection = None
        try:

            def cancelled():
                return stop.is_set() or save_generation_retired(s)

            if cancelled():
                return
            worker = asyncio.create_task(
                asyncio.to_thread(s.read_partial_library, snapshot, base, index, cancelled)
            )
            try:
                projection = await asyncio.shield(worker)
            except asyncio.CancelledError:
                stop.set()
                owned_base, base = base, None

                def release_orphan(done):
                    try:
                        result = done.result()
                        if result is not None:
                            result[1].close()
                    except (asyncio.CancelledError, OSError, RuntimeError, ValueError):
                        pass
                    finally:
                        owned_base.close()

                worker.add_done_callback(release_orphan)
                raise
            if self.signal is not stop or stop.is_set() or not self.available():
                return
            current = s.acquire_library_images()
            try:
                new = self._key(current, s.library)
            finally:
                current.close()
            if new != key:
                self.refresh()
                return
            self.index = index
            if projection is None and (self.adopted or self.return_busy):
                projection = snapshot, s.acquire_library_images()
            if projection is not None:
                self.pending = (key, projection, snapshot)
                projection = None
                self.resume()
        except (OSError, ValueError, RuntimeError):
            # Shared full-work library remains usable if a root or pin retired.
            # Resolve a returning tab even when its source vanished. Use the
            # same current-generation and viewer gates as a successful scan.
            if self.return_busy and self.signal is stop and not stop.is_set() and self.available():
                try:
                    fallback = s.acquire_library_images()
                except (OSError, RuntimeError, ValueError):
                    # A retired generation may no longer offer even a shared pin.
                    self._finish_return()
                    self.view.reload(preserve=True, after_viewer=True, refresh_bookmark_view=False)
                else:
                    self.pending = (key, (snapshot, fallback), snapshot)
                    self.resume()
        finally:
            if projection is not None:
                projection[1].close()
            if base is not None:
                base.close()
            if self.recheck and self.task is asyncio.current_task():
                self.recheck = False
                self.task = None
                if self.available():
                    self.refresh()

    def resume(self):
        if not self.pending:
            return
        v, s = self.view, self.view.services
        if not self.available():
            self.recheck = False
            self.discard()
            return
        if v._viewer_state.viewer_open:
            return  # do not close or rebuild an active viewer
        key, (snapshot, pin), base_snapshot = self.pending
        self.pending = None
        try:
            current = s.acquire_library_images()
            try:
                valid = self._key(current, s.library) == key
            finally:
                current.close()
            if not valid:
                self.refresh()
                return
            # reload takes its filters/selection/scroll from the live view now,
            # never from the older worker request.
            # Never add current history to a previously decorated snapshot.
            self._finish_return()
            private_history = []
            displayed = s.library_snapshot(base=snapshot, history_cache=private_history)
            v.reload(
                preserve=True,
                refresh_bookmark_view=False,
                _projection=(s.library_snapshot(), displayed, pin, key[0]),
            )
            if v._image_provider is pin or getattr(v, "_accepted_partial_input", None) is pin:
                self.adopted = pin.token != key[0]
                sparse = tuple(w for w in v.state.snapshot.works if w.display_only_pages)
                if self.adopted and sparse:
                    from ..sparse_display import overlay_snapshot
                    snapshot = overlay_snapshot(snapshot, sparse)
                    private_history = []
                self.raw_snapshot = snapshot if self.adopted else None
                self.history_cache = private_history if self.adopted else []
        finally:
            if v._image_provider is not pin:
                pin.close()

    def close(self):
        self._finish_return()
        self.enabled = False
        self.recheck = False
        self.discard()
        self.raw_snapshot = None
        self.history_cache.clear()
        self.index = None
