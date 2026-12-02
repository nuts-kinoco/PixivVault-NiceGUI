"""既存カードとビューアを保って値を更新する、代表的な閲覧経路。"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from inspect import isawaitable

from nicegui import ui

from .view_lifetime import register_view_cleanup
from ..models import Artwork
from ..library_media_registry import PinnedLibraryImages
from ..services import ApplicationServices
from ..state import GalleryState
from ..viewer_metadata import author_browse_available
from .grid_layout import MAX_COLUMNS
from .card_context_menu import MenuEntry
from .card_grid import CardGrid, MoreCell
from .card_size_control import size_buttons, update_size_buttons
from .viewer_controller import ViewerController


@dataclass
class GalleryCard:
    """Server-side presentation and actions for one keyed browser card."""
    data: dict


class GalleryView(ViewerController):
    """サーバー側イベント結線も単体検証できる画面単位の所有者。"""

    SIZE_COLS = MAX_COLUMNS

    def __init__(self, services: ApplicationServices, *, card_size: str = "large",
                 on_size_change=None, defer_empty_viewer=False, defer_empty_grid=False) -> None:
        self.services = services
        self.state = GalleryState(services.artworks)
        self.state.set_card_size(card_size)
        self._on_size_change = on_size_change
        self.cards: dict[str, GalleryCard] = {}
        self._card_artworks: dict[str, Artwork] = {}
        self._artwork_provider = services.images
        self._thumbnail_pin = None
        self._resolved_page_counts: dict[str, int] = {}
        self.client = ui.context.client
        register_view_cleanup(self.client, self.close)

        with ui.column().classes("pv-gallery w-full gap-3") as self.root:
            with ui.element("div").classes("pv-toolbar") as self.toolbar:
                self.search_input = ui.input(
                    placeholder="作品名・作者・タグで検索",
                    on_change=lambda event: self.search(event.value),
                ).props("outlined dense clearable debounce=200 data-testid=gallery-search").classes("pv-search")
                self.search_input.on("keydown.enter", lambda _: self.search(self.search_input.value))
                ui.button("検索", on_click=lambda: self.search(self.search_input.value)).props(
                    "data-testid=gallery-search-submit")
                with ui.row().classes("items-center no-wrap gap-2").style("flex:none"):
                    ui.label("カードサイズ").classes("pv-subtitle")
                    self.size_buttons = size_buttons(self.change_size, prefix="gallery")
                self._update_size_buttons()
            self.counter = ui.label().classes("pv-counter")
            with ui.element("div").classes("pv-gallery-scroll").props("data-testid=gallery-scroll"):
                if defer_empty_grid:
                    from .deferred_slot import DeferredSlot
                    grid_slot = DeferredSlot()
                else:
                    grid_slot = None
                self._grid_slot = grid_slot
                with grid_slot if grid_slot is not None else nullcontext():
                    self.grid = CardGrid(self._grid_event).classes("pv-grid").style(
                        f"--pv-max-cols:{self.SIZE_COLS[card_size]}")
                    self.more_cell = self.more_button = MoreCell(self.grid)
            self.empty = ui.label("該当する作品がありません").classes("pv-empty")

        self.viewer = None
        self._viewer_state = self.state
        self._viewer_active = True
        self._viewer_slot = self.root.parent_slot if defer_empty_viewer else None
        if self._viewer_slot is None:
            self._build_viewer()
        else:
            self._bind_viewer_escape(self.root)
        self.render_gallery()

    def _build_viewer(self):
        self._init_viewer(self.services, self.state, self.root, bind_host_escape=self._viewer_slot is None)

    def _card_source(self, art: Artwork):
        return self.services.images.url(art.work_id, 0, 'thumb')

    def _card_heart(self, art: Artwork) -> bool:
        return False

    def _card_menu(self, art: Artwork):
        state = self.state
        return f'gallery-ctx-{art.work_id}', (
            MenuEntry('author', '作者ページを開く', on_click=lambda: self.open_card_author(art, state),
                      enabled=author_browse_available(self.services, self._viewer_reader(), art.author_id),
                      testid='gallery-author-open'),
        )

    def _card_quick_actions(self, art: Artwork):
        return ()

    def _card_data(self, art: Artwork, rank: int):
        source = self._card_source(art)
        menu_id, entries = self._card_menu(art)
        return dict(work_id=art.work_id, rank=f'#{rank}', src=source, title=art.title,
                    author=art.author, author_id=art.author_id, heart=self._card_heart(art), menu_id=menu_id,
                    open_without_image=True,
                    actions=[dict(key=e.key, label=e.label, icon=e.icon, enabled=e.enabled,
                                  testid=e.testid, disabled_reason=e.disabled_reason)
                             for e in self._card_quick_actions(art)],
                    menu=[dict(key=e.key, label=e.label, icon=e.icon, enabled=e.enabled,
                               href=e.href, testid=e.testid or f'{menu_id}-{e.key}',
                               disabled_reason=e.disabled_reason)
                          for e in entries])

    async def _grid_event(self, event):
        await self.dispatch_card_event(event.args)

    async def dispatch_card_event(self, args):
        if (not self._viewer_active or self.state.closed or type(args) is not dict
                or type(args.get('epoch')) is not int or args['epoch'] != self.grid.render_epoch):
            return
        work_id, action = args.get('work_id'), args.get('action')
        if action == 'more' and work_id is None:
            if self.more_cell.visible and self.more_button.enabled:
                self.more()
            return
        card = self.cards.get(work_id) if type(work_id) is str else None
        if card is None:
            return
        if action == 'open':
            self.open(work_id)
            return
        # Recheck current availability before entering the existing action handler.
        art = self._card_artworks[work_id]
        _, entries = self._card_menu(art)
        for entry in (*entries, *self._card_quick_actions(art)):
            if entry.key == action and entry.enabled and entry.on_click and entry.href is None:
                result = entry.on_click()
                if isawaitable(result):
                    await result
                return

    def _viewer_work_ids(self) -> tuple[str, ...]:
        if self._viewer_state is not self.state:
            return ()
        return tuple(self.cards)

    async def open_card_author(self,art,state,menu=None):
        if (state is not self.state or self.state.closed or not self._viewer_active
                or art not in self.state.visible_items):return
        if menu is not None:menu.close()
        await self._open_author_art(art)

    def _use_artwork_provider(self, provider) -> bool:
        if self._artwork_provider is provider:
            return False
        self._artwork_provider = provider
        self._resolved_page_counts.clear()
        return True

    def open_resolved_artwork(self, artwork: Artwork) -> None:
        old = self.state
        self._use_artwork_provider(self.services.images)
        self._resolved_page_counts[artwork.work_id] = artwork.page_count
        state = GalleryState(
            (artwork if item.work_id == artwork.work_id else item for item in old.artworks),
            page_size=old.page_size,
        )
        state.set_card_size(old.card_size)
        state.set_query(old.query)
        while state.shown_count < old.shown_count and state.has_more:
            state.load_more()
        state.generation = old.generation + 1
        old.close()
        self.state = self._viewer_state = state
        self.open(artwork.work_id)

    def replace_artworks(self, artworks, *, keep_viewer=False) -> None:
        old = self.state
        provider_changed = self._use_artwork_provider(self.services.images)
        resolved = self._resolved_page_counts
        if resolved:
            # A pin can resolve page counts independently of the listing records.
            artworks = tuple(replace(art, page_count=resolved[art.work_id])
                             if art.work_id in resolved and art.page_count != resolved[art.work_id]
                             else art for art in artworks)
        if old.artworks != artworks or provider_changed:
            if not keep_viewer:
                self.close_viewer(restore_focus=False)
            state = GalleryState(artworks, page_size=max(50, len(artworks)))
            state.set_card_size(old.card_size)
            state.set_query(old.query)
            state.generation = old.generation + 1
            if not keep_viewer or old is not self._viewer_state:
                old.close()
            self.state = state
            if not keep_viewer:
                self._viewer_state = state
        self.render_gallery()

    def mount_grid(self) -> None:
        if self._grid_slot is not None and not self._grid_slot.props.get('active'):
            self._grid_slot.mount()

    def render_gallery(self) -> None:
        if self.state.closed:
            return
        if self.viewer is None and self.state.artworks:
            active = self._viewer_active
            with self._viewer_slot:
                self._build_viewer()
            self._viewer_active = active
        artworks = {art.work_id: art for art in self.state.visible_items}
        if artworks or self.state.has_more:
            self.mount_grid()
        prepared = [(work_id, self._card_data(art, rank))
                    for rank, (work_id, art) in enumerate(artworks.items(), start=1)]
        cards = {}
        for work_id, data in prepared:
            card = self.cards.get(work_id)
            if card is None or self._card_artworks[work_id] != artworks[work_id]:
                card = GalleryCard(data)
            else:
                card.data = data
            cards[work_id] = card
        self.cards, self._card_artworks = cards, artworks
        self.grid.publish([card.data for card in cards.values()], action_fields=('src', 'author_id', 'menu', 'actions', 'open_without_image'))
        self.empty.set_visibility(not cards)
        self.more_cell.set_visibility(self.state.has_more)
        self.counter.set_text(f"{self.state.shown_count} / {self.state.total_count} 件表示")
        if self._viewer_active:
            self.prefetch_thumbnails(self.services.images, (wid for wid, card in cards.items() if card.data['src']))

    def prefetch_thumbnails(self, pin, work_ids):
        if isinstance(pin, PinnedLibraryImages):
            if self._thumbnail_pin is not None and self._thumbnail_pin.registry is not pin.registry:
                self._stop_thumbnail_prefetch()
            self._thumbnail_pin = pin
            pin.prefetch_thumbnails(self, work_ids)
        else:
            self._stop_thumbnail_prefetch()

    def _stop_thumbnail_prefetch(self, expected=None):
        pin = self._thumbnail_pin
        if pin is not None and (expected is None or pin is expected):
            pin.registry.cancel_thumbnail_prefetch(self)
            self._thumbnail_pin = None

    def set_viewer_active(self, active: bool) -> None:
        if not active:
            self._stop_thumbnail_prefetch()
        if self.grid.set_active(active):
            if active and self.cards:
                self.grid.retry_failed_images()
            if self.viewer is None:
                self._viewer_active = bool(active)
            else:
                super().set_viewer_active(active)
            if active:
                self.prefetch_thumbnails(self.services.images, (wid for wid, card in self.cards.items() if card.data['src']))

    def search(self, value: str | None = None) -> None:
        if self.state.closed or not self._viewer_active:
            return
        generation = self.state.generation
        self.state.set_query(value or "", preserve_if_unchanged=True)
        if self.state.generation != generation:
            self.close_viewer()
        self.render_gallery()

    def more(self) -> None:
        if self.state.closed or not self._viewer_active:
            return
        self.state.load_more()
        self.render_gallery()

    def change_size(self, size: str) -> None:
        if self.state.closed or not self._viewer_active:
            return
        if self._on_size_change is not None:
            self._on_size_change(size)
        else:
            self.apply_card_size(size)

    def apply_card_size(self, size: str) -> None:
        self.state.set_card_size(size)
        if not self.state.closed:
            self.grid.style(f"--pv-max-cols:{self.SIZE_COLS[size]}")
            self._update_size_buttons()

    def _update_size_buttons(self) -> None:
        update_size_buttons(self.size_buttons, self.state.card_size)

    def close_viewer(self, *, restore_focus: bool = True, park_decoded: bool = False) -> None:
        if self.viewer is not None:
            super().close_viewer(restore_focus=restore_focus, park_decoded=park_decoded)

    def close(self) -> None:
        self._stop_thumbnail_prefetch()
        if self.viewer is None:
            self._viewer_state.close()
            self._viewer_active = False
        else:
            self._close_viewer_controller()
