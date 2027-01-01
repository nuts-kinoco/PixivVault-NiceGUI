"""ウィンドウ全面で表示する、一度だけ構築する画集ビューア。"""

from __future__ import annotations

from collections.abc import Callable

from nicegui import ui

from .management_dialog import bind_menu_open_focus, dismiss_focus_js, focus_region, install_focus_recovery
from .display_time import format_local_date_or_time

from ..models import Artwork
from .card_context_menu import MenuEntry, build_context_menu, open_from_keyboard
from .artwork_page import (
    ArtworkPage, PageButton, PageColumn, PageImage, PageLabel, PageLink, PageMenuItem, PageRow, PageTags, PageTooltip,
)


class ArtworkViewer:
    def __init__(
        self,
        on_previous: Callable[[], None],
        on_next: Callable[[], None],
        on_close: Callable[[], None],
        on_details: Callable[[], None],
        on_retry: Callable[[], None],
        *,
        on_previous_work: Callable[[], None] | None = None,
        on_next_work: Callable[[], None] | None = None,
        on_spread: Callable | None = None,
        test_id: str = "gallery-viewer",
        image_test_id: str = "viewer-image",
        context_hide: bool = True,
    ) -> None:
        self.dialog = self  # GalleryView's existing dialog.open()/close() call sites.
        self.client = ui.context.client
        install_focus_recovery(self.client)
        self._is_open = False
        self.has_opened = False
        self._zoom_generation = 0
        with ArtworkPage() as self.page, PageColumn().classes("pv-viewer pv-viewer-overlay hidden").style("position:fixed;inset:0").props(
            "tabindex=-1 role=dialog aria-label=画集ビューア aria-modal=true aria-hidden=true "
            "data-pv-focus-region "
            f"data-testid={test_id} data-zoom-generation=0 data-zoom-ready=false data-viewer-pending=false"
        ) as self.root:
                with ui.row().classes("pv-viewer-header w-full items-center"):
                    ui.label("画集ビューア").classes("pv-viewer-heading")
                    self.previous_work = PageButton(
                        "前の作品", icon="skip_previous",
                        on_click=on_previous_work or (lambda: None), color=None,
                    ).classes("pv-hit28 pv-viewer-header-action").props(
                        "flat dense no-caps aria-label=前の作品 data-testid=viewer-prev-work")
                    self.previous_work.tooltip("前の作品（PageUp）")
                    self.previous_work.set_visibility(False)
                    self.previous_work.set_enabled(False)
                    self.next_work = PageButton(
                        "次の作品", icon="skip_next",
                        on_click=on_next_work or (lambda: None), color=None,
                    ).classes("pv-hit28 pv-viewer-header-action").props(
                        "flat dense no-caps aria-label=次の作品 data-testid=viewer-next-work")
                    self.next_work.tooltip("次の作品（PageDown）")
                    self.next_work.set_visibility(False)
                    self.next_work.set_enabled(False)
                    ui.space()
                    with ui.row().classes('items-center gap-1 no-wrap pv-viewer-position'):
                        self.counter = PageLabel().classes('pv-counter').props('data-testid=viewer-position')
                        self.work_position = PageLabel().classes('pv-counter pv-viewer-work-position').props('aria-hidden=true')
                        ui.element('span').classes('sr-only').props(
                            'role=status aria-live=polite aria-atomic=true data-testid=viewer-position-announcement')
                    self.spread_button = self.spread_menu = self.binding_right = self.binding_left = None
                    self.cover_item = self.target_item = None
                    if on_spread is not None:
                        self.spread_button = PageButton('見開き', color=None, on_click=lambda: on_spread('viewer_layout')).props(
                            'flat dense no-caps aria-pressed=false data-testid=viewer-spread').classes('pv-hit28 pv-spread-toggle')
                    self.quality_button = PageButton('原寸を表示', icon='high_quality', color=None).classes('pv-hit28').props(
                        'flat dense no-caps data-testid=viewer-quality-toggle '
                        'aria-label=現在のページを原寸で表示')
                    self.quality_button.tooltip("高画質（原寸）に切り替え")
                    self.quality_button.set_enabled(False)
                    self.download_button = self._unavailable_action("download", "個別DL", "個別ダウンロード")
                    self.bookmark_button = self._unavailable_action("favorite_border", "ブクマ", "ブックマーク")
                    self.follow_button = self._unavailable_action("person_add", "フォロー", "作者フォロー")
                    with ui.button(icon='more_vert', color=None).classes('pv-hit28').props(
                            'flat round aria-label=作品メニュー data-testid=viewer-work-menu') as work_menu_button:
                        with bind_menu_open_focus(ui.menu()) as work_menu:
                            focus_region(work_menu, work_menu_button)
                            if on_spread is not None:
                                self.spread_menu = PageMenuItem('見開き', on_click=lambda: on_spread('viewer_layout')).props(
                                    'role=menuitemcheckbox aria-checked=false data-testid=viewer-spread-menu').classes('pv-spread-menu')
                                self.binding_right = PageMenuItem('綴じ方向：右綴じ（既定）',
                                    on_click=lambda: on_spread('viewer_binding', 'right')).props('role=menuitemradio')
                                self.binding_left = PageMenuItem('綴じ方向：左綴じ',
                                    on_click=lambda: on_spread('viewer_binding', 'left')).props('role=menuitemradio')
                                self.cover_item = PageMenuItem('表紙を単独で表示', on_click=lambda: on_spread('viewer_cover')).props(
                                    'role=menuitemcheckbox')
                                self.target_item = PageMenuItem('操作対象ページを切替', on_click=lambda: on_spread('target'))
                                self.target_item.set_visibility(False)
                            self.pixiv_link = PageLink('Pixivで作品を開く…', new_tab=True).classes('p-3 pv-focus-ring').props(
                                'data-testid=viewer-pixiv-link')
                            self.pixiv_link.props['rel'] = 'noopener noreferrer'
                    self.close_button = ui.button(
                        icon="close", color=None
                    ).classes("pv-hit28").props("flat round aria-label=閉じる data-testid=viewer-close")
                    self.close_button.tooltip("閉じる（Escでも可）")
                    self.close_button.on("click", on_close,
                                         js_handler=dismiss_focus_js(self.root, hide_immediately=True))
                with ui.element("div").classes("pv-viewer-stage") as self.stage:
                    self._build_context_menu(context_hide)
                    self.previous_page = PageButton(
                        icon="chevron_left", on_click=on_previous, color=None
                    ).props("flat round aria-label=前のページ").classes("pv-viewer-page-prev pv-hit28")
                    with self.previous_page:
                        self.previous_nav_tip = PageTooltip("前のページ（←）")
                    with ui.element("div").classes("pv-viewer-viewport").props(
                        "data-testid=viewer-zoom-viewport role=region aria-label=作品画像の拡大と移動"
                    ) as self.viewport:
                        with ui.element("div").classes("pv-viewer-zoom-plane") as self.zoom_plane:
                            self.image = PageImage(alt="作品画像", retain_previous=True, auto_reveal=True).props(
                                f"data-testid={image_test_id}"
                            ).classes("pv-view-art")
                            self.image.on("click", lambda _: self._close_details_on_image_click(on_details))
                    self.next_page = PageButton(
                        icon="chevron_right", on_click=on_next, color=None
                    ).props("flat round aria-label=次のページ").classes("pv-viewer-page-next pv-hit28")
                    with self.next_page:
                        self.next_nav_tip = PageTooltip("次のページ（→）")
                    with ui.row().classes("pv-viewer-zoom-tools items-center").props(
                        "role=group aria-label=画像の拡大縮小"
                    ) as self.zoom_tools:
                        self.zoom_out = PageButton("−", color=None).classes('pv-hit28').props(
                            "flat dense aria-label=縮小 data-testid=viewer-zoom-out")
                        self.zoom_value = ui.label("100%").classes("pv-viewer-zoom-value").props(
                            "role=status aria-live=polite aria-atomic=true data-testid=viewer-zoom-value")
                        self.zoom_in = PageButton("+", color=None).classes('pv-hit28').props(
                            "flat dense aria-label=拡大 data-testid=viewer-zoom-in")
                        self.zoom_reset = PageButton("元に戻す", color=None).classes('pv-hit28').props(
                            "flat dense aria-label=倍率と位置をリセット data-testid=viewer-zoom-reset")
                        self.zoom_help = ui.label("ホイールまたは＋／−で拡大縮小、0でリセット。拡大中はドラッグで移動").classes(
                            "pv-viewer-zoom-help")
                        ui.tooltip("ホイール・＋／−で拡大縮小、0でリセット。拡大中はドラッグで移動")
                    self.zoom_tools.props(f"aria-describedby={self.zoom_help.html_id}")
                    with PageColumn().classes('pv-viewer-feedback items-center gap-2'):
                        self.image_status = PageLabel().classes("pv-subtitle pv-viewer-status")
                        self.page_recovery = self._recovery_controls('page')
                    self.spread_status = PageLabel().classes('pv-spread-status pv-subtitle').props('role=status')
                    self.spread_target = PageLabel().classes('pv-spread-target pv-subtitle').props('role=status')
                    self.retry_button = PageButton(
                        "画像を再読込", on_click=on_retry, color=None
                    ).props("flat").classes("pv-viewer-retry pv-hit28")
                    with PageColumn().classes("pv-description pv-viewer-details gap-2").props(
                        'data-testid=viewer-detail-panel aria-busy=false'
                    ) as self.details_panel:
                        with PageColumn().classes('pv-detail-skeleton-lines').props(
                            'aria-hidden=true data-testid=viewer-detail-description-skeleton'
                        ) as self.description_skeleton:
                            for _ in range(3):
                                ui.element('div').classes('pv-detail-skeleton-bar').props(
                                    'data-testid=viewer-detail-skeleton-bar')
                        self.description = PageLabel().classes("whitespace-pre-wrap")
                        with PageRow().classes('pv-detail-skeleton-tags').props(
                            'aria-hidden=true data-testid=viewer-detail-tags-skeleton'
                        ) as self.tags_skeleton:
                            for _ in range(3):
                                ui.element('div').classes('pv-detail-skeleton-chip').props(
                                    'data-testid=viewer-detail-skeleton-chip')
                        self.tags_heading = PageLabel('作品のタグ').classes('pv-subtitle')
                        self.tags = PageTags().classes("gap-1 flex-wrap").props('data-testid=viewer-detail-tags')
                        self.ai_tags_heading = PageLabel('AI予測').classes('pv-subtitle')
                        self.ai_tags = PageTags().classes('gap-1 flex-wrap').props('data-testid=viewer-detail-ai-tags')
                        self.numbers = PageLabel().props('data-testid=viewer-detail-numbers')
                        self.detail_status = PageLabel().props('role=status data-testid=viewer-detail-status')
                        self.detail_recovery = self._recovery_controls('detail')
                with ui.column().classes("pv-viewer-bottom w-full"):
                    with ui.row().classes("pv-viewer-info w-full items-center"):
                        self.title = PageLabel().classes("pv-view-title")
                        ui.element("span").classes("pv-viewer-info-separator").style("width:1px;height:14px")
                        self.author = PageButton(color=None).classes('pv-subtitle pv-hit28').props(
                            'flat dense no-caps data-testid=viewer-author-open')
                        self.author_button = self.author
                        self.author_button.tooltip('作者の作品を表示')
                        ui.space()
                        self.details_button = PageButton(
                            "詳細", on_click=on_details, color=None
                        ).classes('pv-hit28').props('flat aria-expanded=false')
                        self.details_button.props['aria-keyshortcuts'] = 'Tab I'
                        keyboard_help = ui.label(
                            'Tab または I で詳細を開閉。Shift+Tab で前へ、Shift+右矢印で次の操作へ移動。'
                        ).classes('pv-viewer-zoom-help')
                        self.root.props['aria-describedby'] = keyboard_help.html_id
                        self.details_button.tooltip('Tab / I：詳細、Shift+Tab：前の操作、Shift+→：次の操作')
                    self.action_status = PageLabel().classes('pv-subtitle')
                    self.action_status.set_visibility(False)
        self._detail_tags = ()
        self._ai_predictions = ()
        self._visible_ai_tags = ()
        self._details_open = False
        self._detail_numbers = dict(date=None, bookmarks=None, views=None, width=None, height=None, saved=None)
        self._detail_loading = False
        self.set_zoom_ready(False)
        self.set_details_open(False)
        self.set_status("")

    @staticmethod
    def _recovery_controls(area):
        with PageRow().classes('items-center justify-center') as row:
            retry = PageButton('再試行').props(f'outline data-testid=viewer-{area}-retry')
            own = PageButton('自分のアカウントで開く').props(f'outline data-testid=viewer-{area}-own')
            link = PageLink('Pixiv の作品ページ', new_tab=True).props(
                f'rel="noopener noreferrer" data-testid=viewer-{area}-pixiv')
        row.set_visibility(False)
        return row, retry, own, link

    def bind_transport(self) -> None:
        """Start ordered updates once the controller has wired the initial elements."""
        self.page.bind(
            self.root, self.counter, self.work_position, self.quality_button, self.download_button,
            self.bookmark_button, self.follow_button, self.image, self.image_status,
            self.retry_button, self.previous_page, self.next_page, self.previous_nav_tip, self.next_nav_tip,
            self.previous_work, self.next_work, self.zoom_out,
            self.zoom_in, self.zoom_reset, self.action_status, self.details_panel,
            self.description_skeleton, self.description, self.tags_skeleton, self.tags_heading, self.tags,
            self.ai_tags_heading, self.ai_tags,
            self.numbers, self.detail_status, self.details_button, self.title, self.author,
            self.pixiv_link, *self.page_recovery, *self.detail_recovery, *self.context_items.values(),
            self.spread_status, self.spread_target,
            *(element for element in (self.spread_button, self.spread_menu, self.binding_right,
                                      self.binding_left, self.cover_item, self.target_item) if element is not None),
        )

    def set_spread_controls(self, *, enabled, rtl, cover, pair, target, reason) -> None:
        self.spread_button.props['aria-pressed'] = str(enabled).lower()
        for item, checked in ((self.spread_menu, enabled), (self.binding_right, rtl),
                              (self.binding_left, not rtl), (self.cover_item, cover)):
            item.props['aria-checked'] = str(checked).lower()
        self.target_item.set_visibility(target is not None)
        self.spread_status.set_text(reason)
        self.spread_target.set_text(f'操作対象：ページ {target}' if target is not None else '')
        self.set_navigation_labels('前の見開き' if pair else '前のページ',
                                   '次の見開き' if pair else '次のページ')

    def set_navigation_labels(self, previous, following):
        self.previous_page.props['aria-label'] = previous
        self.next_page.props['aria-label'] = following
        self.previous_page.update()
        self.next_page.update()
        self.previous_nav_tip.set_text(previous + '（←）')
        self.next_nav_tip.set_text(following + '（→）')

    def _build_context_menu(self, with_hide: bool) -> None:
        """画集ビューアの右クリックメニュー。"""
        entries = [
            MenuEntry('pixiv', 'Pixivで作品ページを開く…', href='', enabled=False,
                      testid='viewer-context-pixiv'),
            MenuEntry('author', '作者ページを開く', enabled=False,
                      testid='viewer-context-author'),
            MenuEntry('pixiv_author', 'Pixivで作者ページを開く…', href='', enabled=False,
                      testid='viewer-context-pixiv-author'),
        ]
        if with_hide:
            entries.append(MenuEntry('hide', '出さない',
                                     enabled=False,
                                     testid='viewer-context-hide'))
        entries.append(MenuEntry('folder', '保存フォルダを開く…',
                                 enabled=False,
                                 testid='viewer-context-folder'))
        self.context_menu, self.context_items = build_context_menu(entries, testid='viewer-context-menu', item_type=PageMenuItem)
        bind_menu_open_focus(self.context_menu)
        open_from_keyboard(self.root, self.context_menu)

    def set_context_target(self, artwork: Artwork, *, hide_ok: bool, folder_ok: bool) -> None:
        """作品を開くたびに、右クリック項目の遷移先と有効・無効を現在の作品へ合わせる。"""
        from ..viewer_metadata import pixiv_url
        for key, url in (('pixiv', pixiv_url(artwork.work_id)),
                         ('pixiv_author', pixiv_url(artwork.author_id, author=True))):
            item = self.context_items[key]
            if item.props.get('href') != (url or ''):
                item.props['href'] = url or ''
            item.set_enabled(url is not None)
        self.context_items['author'].set_enabled(pixiv_url(artwork.author_id, author=True) is not None)
        if 'hide' in self.context_items:
            self.context_items['hide'].set_enabled(bool(hide_ok))
        self.context_items['folder'].set_enabled(bool(folder_ok))

    @staticmethod
    def _unavailable_action(icon: str, label: str, purpose: str):
        button = PageButton(label, icon=icon, color=None).props("flat no-caps").classes("pv-viewer-header-action pv-hit28")
        button.props(f"aria-label={purpose}")
        button.set_enabled(False)
        button.tooltip("表示中の1ページを専用保存先へ保存します" if purpose == "個別ダウンロード" else
                       "Cookie接続後、表示中の作品・作者への変更を明示操作で送信します")
        return button

    def set_zoom_ready(self, ready: bool) -> None:
        """Only a decoded, current image may be enlarged or dragged."""
        self.root.props["data-zoom-ready"] = "true" if ready else "false"
        for button in (self.zoom_in, self.zoom_out, self.zoom_reset):
            button.set_enabled(ready)
        self.root.update()

    def set_quality_mode(self, variant: str, *, supported: bool, ready: bool) -> None:
        """Display actual source-quality state; never claim full-res on failure."""
        if variant not in {'view','original'}:
            raise ValueError('unsupported viewer quality')
        self.root.props['data-viewer-quality'] = variant
        self.quality_button.set_enabled(bool(supported and ready))
        self.quality_button.set_text('通常画質に戻す' if variant == 'original' else '原寸を表示')
        self.quality_button.props['aria-label'] = (
            '通常画質に戻す' if variant == 'original' else '現在のページを原寸で表示')
        self.quality_button.update()

    def reset_zoom(self) -> None:
        """Changing a request invalidates the previous page's client-side transform."""
        self._zoom_generation += 1
        self.root.props["data-zoom-generation"] = str(self._zoom_generation)
        self.set_zoom_ready(False)

    def _zoom_script(self) -> str:
        # Installed once on the mounted viewer. Pointer movement stays in the
        # browser; no image GET or Python round-trip is needed for each pixel.
        return r"""
        (() => {
            const viewer = document.getElementById('__ROOT_ID__');
            if (!viewer) return;
            const viewport = viewer.querySelector('[data-testid="viewer-zoom-viewport"]');
            const plane = viewport?.querySelector('.pv-viewer-zoom-plane');
            const value = viewer.querySelector('[data-testid="viewer-zoom-value"]');
            if (!viewport || !plane || !value) return;
            if (viewport.__pvZoomController) {
                viewport.__pvZoomController.reset();
                return;
            }

            const maxScale = 4;
            const step = 1.25;
            let scale = 1, offsetX = 0, offsetY = 0, pointer = null;
            let suppressClick = false;
            let generation = viewer.dataset.zoomGeneration;
            const currentImage = () => {
                if (viewer.getAttribute('aria-hidden') !== 'false' ||
                    viewer.dataset.zoomReady !== 'true') return null;
                const image = plane.querySelector('img[data-pv-displayed="true"]');
                return image?.complete && image.naturalWidth > 0 && image.naturalHeight > 0
                    ? image : null;
            };
            const bounds = () => {
                const rect = viewport.getBoundingClientRect();
                const image = currentImage();
                if (!image || !rect.width || !rect.height) return {x: 0, y: 0};
                if (image.closest('[data-pv-spread=true]')) {
                    const images = [...plane.querySelectorAll('img[data-pv-displayed=true]')];
                    const half = rect.width / 2;
                    const height = Math.max(...images.map(node => Math.min(rect.height,
                        half * node.naturalHeight / node.naturalWidth)));
                    return {x: rect.width * (scale - 1) / 2, y: Math.max(0, (height * scale - rect.height) / 2)};
                }
                const fit = Math.min(rect.width / image.naturalWidth, rect.height / image.naturalHeight);
                return {
                    x: Math.max(0, (image.naturalWidth * fit * scale - rect.width) / 2),
                    y: Math.max(0, (image.naturalHeight * fit * scale - rect.height) / 2),
                };
            };
            const paint = () => {
                const limit = bounds();
                offsetX = Math.max(-limit.x, Math.min(limit.x, offsetX));
                offsetY = Math.max(-limit.y, Math.min(limit.y, offsetY));
                plane.style.transform = `translate3d(${offsetX}px, ${offsetY}px, 0) scale(${scale})`;
                viewport.dataset.zoomScale = String(scale);
                viewport.dataset.zoomX = String(offsetX);
                viewport.dataset.zoomY = String(offsetY);
                viewport.dataset.zoomed = scale > 1 ? 'true' : 'false';
                viewport.dataset.dragging = pointer ? 'true' : 'false';
                value.textContent = Math.round(scale * 100) + '%';
            };
            const reset = () => {
                scale = 1; offsetX = 0; offsetY = 0; pointer = null; suppressClick = false;
                paint();
            };
            const zoom = (factor, clientX, clientY) => {
                if (!currentImage() || pointer) return;
                const next = Math.max(1, Math.min(maxScale, Math.round(scale * factor * 10000) / 10000));
                if (next === scale) return;
                const rect = viewport.getBoundingClientRect();
                const anchorX = clientX - rect.left - rect.width / 2;
                const anchorY = clientY - rect.top - rect.height / 2;
                offsetX = anchorX - (anchorX - offsetX) * next / scale;
                offsetY = anchorY - (anchorY - offsetY) * next / scale;
                scale = next;
                if (scale === 1) { offsetX = 0; offsetY = 0; }
                paint();
            };
            const centerZoom = factor => {
                const rect = viewport.getBoundingClientRect();
                zoom(factor, rect.left + rect.width / 2, rect.top + rect.height / 2);
            };

            viewport.addEventListener('wheel', event => {
                if (!currentImage() || event.target.closest('.pv-viewer-details')) return;
                event.preventDefault();
                const factor = event.deltaY < 0 ? step : 1 / step;
                centerZoomAtPointer(factor, event);
            }, {passive: false});
            const centerZoomAtPointer = (factor, event) => zoom(factor, event.clientX, event.clientY);
            viewport.addEventListener('pointerdown', event => {
                if (event.button !== 0 || scale <= 1 || !currentImage() ||
                    event.target.closest('button, .pv-viewer-details')) return;
                suppressClick = false;
                pointer = {id: event.pointerId, x: event.clientX, y: event.clientY,
                           startX: event.clientX, startY: event.clientY, moved: false};
            });
            viewport.addEventListener('pointermove', event => {
                if (!pointer || pointer.id !== event.pointerId) return;
                if (!pointer.moved &&
                    Math.hypot(event.clientX - pointer.startX, event.clientY - pointer.startY) > 3) {
                    pointer.moved = true;
                    viewport.setPointerCapture(event.pointerId);
                }
                if (!pointer.moved) return;
                offsetX += event.clientX - pointer.x;
                offsetY += event.clientY - pointer.y;
                pointer.x = event.clientX; pointer.y = event.clientY;
                paint();
                event.preventDefault();
            });
            const endDrag = event => {
                if (!pointer || pointer.id !== event.pointerId) return;
                suppressClick = pointer.moved;
                pointer = null;
                if (viewport.hasPointerCapture(event.pointerId))
                    viewport.releasePointerCapture(event.pointerId);
                paint();
            };
            // A browser image drag cancels the pointer stream while panning.
            viewport.addEventListener('dragstart', event => {
                if (pointer) event.preventDefault();
            });
            viewport.addEventListener('pointerup', endDrag);
            viewport.addEventListener('pointercancel', endDrag);
            viewport.addEventListener('lostpointercapture', endDrag);
            viewport.addEventListener('click', event => {
                if (!suppressClick) return;
                suppressClick = false;
                event.preventDefault();
                event.stopImmediatePropagation();
            }, true);

            const unavailable = node => node?.matches(':disabled, .disabled, [aria-disabled="true"]');
            const pageArrows = '.pv-viewer-page-prev, .pv-viewer-page-next';
            viewer.pvFocusReplacement = focused => {
                const arrow = focused.matches(pageArrows) &&
                    [...viewer.querySelectorAll(pageArrows)].find(button => !unavailable(button));
                return arrow || viewer.querySelector('[data-testid=viewer-close]') || viewer;
            };
            viewer.addEventListener('keydown', event => {
                const tag = event.target?.tagName?.toLowerCase();
                if (event.isComposing || event.ctrlKey || event.altKey ||
                    event.metaKey || ['input', 'textarea', 'select'].includes(tag) ||
                    event.target?.isContentEditable) return;
                // Plain Tab still reaches the shared viewer's detail shortcut.
                if (event.key === 'Tab') event.preventDefault();
                if (event.shiftKey && ['Tab', 'ArrowRight'].includes(event.key)) {
                    event.preventDefault();
                    event.stopPropagation();
                    const direction = event.key === 'Tab' ? -1 : 1;
                    const controls = [...viewer.querySelectorAll('button, a[href], [tabindex]')].filter(
                        node => node.tabIndex >= 0 && !unavailable(node) &&
                            !node.closest('[inert], [aria-hidden="true"]') && node.getClientRects().length);
                    const current = controls.indexOf(event.target);
                    const next = current < 0 ? (direction < 0 ? controls.at(-1) : controls[0]) :
                        controls[(current + direction + controls.length) % controls.length];
                    next?.focus();
                    return;
                }
                if (event.repeat || !currentImage()) return;
                if (event.key === '+' || event.key === '=') centerZoom(step);
                else if (event.key === '-' || event.key === '_') centerZoom(1 / step);
                else if (event.key === '0') reset();
                else return;
                event.preventDefault();
                event.stopPropagation();
            }, true);

            viewer.querySelector('[data-testid="viewer-zoom-in"]').addEventListener(
                'click', () => centerZoom(step));
            viewer.querySelector('[data-testid="viewer-zoom-out"]').addEventListener(
                'click', () => centerZoom(1 / step));
            viewer.querySelector('[data-testid="viewer-zoom-reset"]').addEventListener(
                'click', reset);
            const observer = new MutationObserver(() => {
                const next = viewer.dataset.zoomGeneration;
                if (next !== generation || viewer.getAttribute('aria-hidden') !== 'false') {
                    generation = next;
                    reset();
                }
            });
            observer.observe(viewer, {attributes:true, subtree:true,
                attributeFilter:['data-zoom-generation', 'aria-hidden', 'disabled', 'aria-disabled']});
            let hadSpace;
            let narrow;
            const resize = new ResizeObserver(() => {
                if (!viewport.clientWidth) return;
                const nextNarrow = window.innerWidth < 960;
                if (narrow !== nextNarrow) {
                    const toggle = viewer.querySelector('[data-testid=viewer-spread]');
                    const menu = viewer.querySelector('[data-testid=viewer-work-menu]');
                    if (nextNarrow && toggle && document.activeElement === toggle) menu?.focus();
                    viewer.dataset.pvNarrow = String(nextNarrow);
                    narrow = nextNarrow;
                }
                const hasSpace = viewport.clientWidth >= 720;
                if (hasSpace !== hadSpace) {
                    hadSpace = hasSpace;
                    viewer.dispatchEvent(new CustomEvent('pv-spread-resize', {detail:hasSpace}));
                }
                paint();
            });
            resize.observe(viewport);
            const position = viewer.querySelector('[data-testid=viewer-position]');
            const announcement = viewer.querySelector('[data-testid=viewer-position-announcement]');
            let announceTimer;
            const announce = () => {
                clearTimeout(announceTimer);
                if (viewer.getAttribute('aria-hidden') === 'true') {
                    announcement.textContent = '';
                    return;
                }
                announceTimer = setTimeout(() => {
                    const value = position.getAttribute('aria-label') || '';
                    if (announcement.textContent !== value) announcement.textContent = value;
                }, 180);
            };
            const positionObserver = new MutationObserver(announce);
            positionObserver.observe(position, {attributes:true, attributeFilter:['aria-label']});
            positionObserver.observe(viewer, {attributes:true, attributeFilter:['aria-hidden']});
            viewport.__pvZoomController = {reset, dispose() {
                observer.disconnect(); resize.disconnect(); positionObserver.disconnect(); clearTimeout(announceTimer);
            }};
            announce();
            reset();
        })();
        """.replace("__ROOT_ID__", self.root.html_id)

    @property
    def is_open(self) -> bool:
        return self._is_open

    def open(self) -> None:
        if self._is_open:
            return
        self._is_open = True
        self.has_opened = True
        self.root.classes(remove="hidden")
        self.root.props("aria-hidden=false data-viewer-pending=false")
        self.page.after_state(f"""(() => {{
            const node = document.getElementById('{self.root.html_id}');
            if (!node) return;
            delete node.dataset.pvAutoRevealed;
            const generation = (node.__pvFocusGeneration || 0) + 1;
            node.__pvFocusGeneration = generation;
            node.pvFocusOrigin ??= document.activeElement;
            requestAnimationFrame(() => {{
                if (node.__pvFocusGeneration === generation && node.isConnected &&
                    node.getClientRects().length &&
                    !node.closest('[inert], [aria-hidden="true"]'))
                    (node.querySelector('[data-testid=viewer-close]') || node).focus({{preventScroll:true}});
            }});
        }})()""")
        self.page.after_state(self._zoom_script())

    def close(self, *, restore_focus: bool = True) -> None:
        # A tab departure also invalidates a queued focus restoration from a prior close.
        pending = self.root.props.get("data-viewer-pending") == "true"
        if not self.has_opened and not pending:
            return
        was_open = self._is_open
        self._is_open = False
        self.reset_zoom()
        self.root.props("aria-hidden=true data-viewer-pending=false")
        self.root.classes(add="hidden")
        if was_open or pending or self.client._response_built:
            self.page.after_state(f"""(() => {{
                const node = document.getElementById('{self.root.html_id}');
                if (!node) return;
                delete node.dataset.pvAutoRevealed;
                const generation = (node.__pvFocusGeneration || 0) + 1;
                node.__pvFocusGeneration = generation;
                const previous = node.pvFocusOrigin;
                node.pvFocusOrigin = null;
                const atViewport = window.pvFocus.viewportVersion();
                if ({str(restore_focus and (was_open or pending)).lower()}) requestAnimationFrame(() => {{
                    if (node.__pvFocusGeneration === generation &&
                        node.getAttribute('aria-hidden') === 'true' && previous)
                        window.pvFocus.restore({{origin: previous, excluded: node, replaceFallback: node, atViewport}});
                }});
            }})()""")

    def focus_after_close(self, target, *, opener=None) -> None:
        """Focus a replacement opener after its containing view redraws."""
        lookup = opener or 'null'
        self.page.after_state(f"""(() => {{
            const viewer = document.getElementById('{self.root.html_id}');
            if (!viewer) return;
            const generation = viewer.__pvFocusGeneration;
            const atViewport = window.pvFocus.viewportVersion();
            requestAnimationFrame(() => {{
                const opener = {lookup};
                const fallback = document.getElementById('{target.html_id}');
                if (viewer.isConnected && viewer.__pvFocusGeneration === generation &&
                    viewer.getAttribute('aria-hidden') === 'true') {{
                    window.pvFocus.restore({{origin: opener, excluded: viewer, alternatives: [fallback],
                                            replaceFallback: viewer, atViewport}});
                    if (fallback?.hasAttribute('data-pv-return-probe') && document.activeElement !== fallback)
                        fallback.dispatchEvent(new Event('pv-return-missed'));
                }}
            }});
        }})()""")

    def set_metadata(self, artwork: Artwork, page_no: int) -> None:
        if not 0 <= page_no < artwork.page_count:
            raise ValueError("page_no out of range")
        self.title.set_text(artwork.title)
        self.title.props['title'] = artwork.title
        self.author.set_text(artwork.author)
        self.author.props['title'] = artwork.author
        self.author.props['aria-label'] = f'作者を開く：{artwork.author}…'
        self.description.set_text(artwork.description)
        self.set_ai_predictions(())
        self.set_detail_values(artwork.description,artwork.tags,artwork.create_date,artwork.bookmark_count)
        # A new work/page starts with its own allocation. Once a lazy read starts,
        # retain that bounded viewport through success, empty data, and failure.
        self.details_panel.classes(remove='pv-viewer-details-reserved')
        from ..viewer_metadata import pixiv_url
        url = pixiv_url(artwork.work_id)
        self.pixiv_link.set_visibility(url is not None)
        if self.pixiv_link.props.get('href') != (url or ''):
            self.pixiv_link.props['href'] = url or ''
        self.set_page_position((page_no,), artwork.page_count)
        self.previous_page.set_visibility(artwork.page_count > 1)
        self.next_page.set_visibility(artwork.page_count > 1)
        self.previous_page.set_enabled(page_no > 0)
        self.next_page.set_enabled(page_no + 1 < artwork.page_count)

    def set_work_navigation(self, *, visible: bool, has_previous: bool, has_next: bool) -> None:
        self.previous_work.set_visibility(visible)
        self.next_work.set_visibility(visible)
        self.previous_work.set_enabled(visible and has_previous)
        self.next_work.set_enabled(visible and has_next)

    def set_page_position(self, pages, count, work_position=None):
        span = str(pages[0] + 1) if len(pages) == 1 else f'{pages[0] + 1}–{pages[-1] + 1}'
        work = f'· 作品 {work_position[0]} / {work_position[1]}' if work_position else ''
        label = f'ページ {span} / {count}'
        if work:
            label += ' ' + work
        self.counter.set_text(f'ページ {span} / {count}' if len(pages) > 1 else f'{span}/{count}')
        self.counter.props.update({'aria-label': label, 'title': label})
        self.work_position.set_text(work)

    def _render_detail_numbers(self) -> None:
        info = self._detail_numbers
        def known(value): return str(value) if value is not None else '不明'
        resolution = f"{info['width']} × {info['height']}" if info['width'] is not None and info['height'] is not None else '不明'
        text = f"投稿日 {format_local_date_or_time(info['date'])} · ブクマ {known(info['bookmarks'])} · 閲覧 {known(info['views'])} · 解像度 {resolution}"
        if info['saved'] is True:
            text += ' · 保存済み'
        elif info['saved'] is False:
            text += ' · 未保存'
        self.numbers.set_text(text)

    def set_saved_status(self, saved: bool | None) -> None:
        self._detail_numbers['saved'] = saved
        self._render_detail_numbers()

    def set_detail_resolution(self, width, height):
        self._detail_numbers.update(width=width, height=height)
        self._render_detail_numbers()

    def set_detail_values(self, description, tags, date=None, bookmarks=None, views=None, width=None, height=None, saved=None):
        self.description.set_text(description)
        tags = tuple(tags)
        if tags != self._detail_tags:
            self._detail_tags = tags
            self.tags.props['tags'] = list(tags)
        self._apply_ai_predictions()
        self._detail_numbers.update(
            date=date, bookmarks=bookmarks, views=views, width=width, height=height,
            saved=self._detail_numbers['saved'] if saved is None else saved,
        )
        self._render_detail_numbers()
        self.detail_status.set_text('')
        self.set_detail_loading(False)

    def set_detail_loading(self, loading: bool) -> None:
        self._detail_loading = bool(loading)
        self.details_panel.props(f"aria-busy={'true' if loading else 'false'}")
        if loading:
            self.details_panel.classes(add='pv-viewer-details-reserved')
        self._sync_detail_visibility()

    def set_ai_predictions(self, predictions):
        self._ai_predictions = tuple(predictions)
        self._apply_ai_predictions()

    def _apply_ai_predictions(self):
        from ..library_filters import normalize_tag
        original = {normalize_tag(tag) for tag in self._detail_tags}
        names = []
        seen = set(original)
        for name, _confidence in self._ai_predictions:
            normalized = normalize_tag(name)
            if normalized and normalized not in seen:
                names.append(name)
                seen.add(normalized)
        self._visible_ai_tags = tuple(names)
        self.ai_tags.props['tags'] = names
        self._sync_detail_visibility()

    def _sync_detail_visibility(self) -> None:
        loading = self._details_open and self._detail_loading
        content = self._details_open and not self._detail_loading
        self.description_skeleton.set_visibility(loading)
        self.tags_skeleton.set_visibility(loading)
        self.description.set_visibility(content)
        self.tags_heading.set_visibility(content)
        self.tags.set_visibility(content)
        self.ai_tags_heading.set_visibility(content and bool(self._visible_ai_tags))
        self.ai_tags.set_visibility(content and bool(self._visible_ai_tags))

    def set_details_open(self, opened: bool) -> None:
        self._details_open = bool(opened)
        self.details_panel.set_visibility(self._details_open)
        self._sync_detail_visibility()
        self.details_button.props(f"aria-expanded={'true' if self._details_open else 'false'}")

    def _close_details_on_image_click(self, on_details: Callable[[], None]) -> None:
        if self._details_open:
            on_details()

    def set_status(self, status: str, error: bool = False) -> None:
        self.image_status.set_text(status)
        self.image_status.set_visibility(bool(status))
        self.image_status.classes(add="pv-viewer-error" if error else "pv-subtitle",
                                  remove="pv-subtitle" if error else "pv-viewer-error")
        self.retry_button.set_visibility(error)
