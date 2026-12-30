"""Existing media views share navigation while keeping independent storage."""
from nicegui import ui
from .novel_save_view import NovelDownloadView, NovelLibraryView
from .ugoira_view import UgoiraDownloadView, UgoiraLibraryView


class MediaView:
    def __init__(self, services, *, library=False, navigate=None,
                 card_size='large', on_size_change=None,on_premium_search=None,navigation_view=None,
                 on_open_preferences=None, active=False):
        self.active = False
        self.closed = False
        self.services = services
        self._library = library
        self._navigate = navigate
        self._card_size = card_size
        self._on_size_change = on_size_change
        self._on_premium_search = on_premium_search
        self._navigation_view = navigation_view
        self._on_open_preferences = on_open_preferences
        self.views = {}
        self._available = set()
        self.tab_buttons = {}
        available = []
        media_read = getattr(services, 'saved_library_media', None)
        readable = media_read() if library and callable(media_read) else ()
        illustrations = services.managed_downloads is not None or 'illustration' in readable
        novels = services.novel_jobs is not None or 'novel' in readable
        ugoira = services.ugoira is not None or 'ugoira' in readable
        if illustrations:
            available.append(('illustration', 'イラスト・漫画'))
        if novels:
            available.append(('novel', '小説'))
        if ugoira:
            available.append(('ugoira', 'うごイラ'))
        if not available:
            raise ValueError('no media owner configured')
        self._available = {key for key, _ in available}
        self.selected = available[0][0]
        with ui.column().classes('pv-gallery w-full').props(
                'data-testid=media-library' if library else 'data-testid=media-download') as self.root:
            with ui.row().classes('pv-toolbar'):
                for key, label in available:
                    self.tab_buttons[key] = ui.button(label, color=None, on_click=lambda _, key=key: self.select(key)).props(
                        f'flat data-testid=media-select-{key}').classes('pv-media-tab')
            if library:
                self._ensure_view(self.selected)
            else:
                for key, _ in available:
                    self._ensure_view(key)
        self.set_active(active)

    def _ensure_view(self, key):
        if key in self.views or key not in self._available or self.closed:
            return self.views.get(key)
        with self.root:
            if key == 'illustration':
                if self._library:
                    from .library_view import LibraryView
                    self.views[key] = LibraryView(
                        self.services, card_size=self._card_size, on_size_change=self._on_size_change,
                        on_premium_search=self._on_premium_search, navigation_view=self._navigation_view,
                        on_open_preferences=self._on_open_preferences)
                else:
                    from .managed_download_view import ManagedDownloadView
                    self.views[key] = ManagedDownloadView(
                        self.services, on_open_preferences=self._on_open_preferences)
            elif key == 'novel':
                self.views[key] = (NovelLibraryView(self.services) if self._library else
                                   NovelDownloadView(self.services, navigate=self._navigate))
            elif key == 'ugoira':
                self.views[key] = (UgoiraLibraryView(self.services) if self._library else
                                   UgoiraDownloadView(self.services, navigate=self._navigate))
        return self.views[key]

    def select(self, key):
        if self.closed or key not in self._available or key == self.selected:
            return
        self._ensure_view(key)
        self.selected = key
        self.set_active(self.active)

    def set_active(self, active):
        self.active = bool(active) and not self.closed
        for key, button in self.tab_buttons.items():
            selected = key == self.selected
            pressed = str(selected).lower()
            has_active = 'pv-tab-active' in button._classes
            if button.props.get('aria-pressed') != pressed or has_active != selected:
                button.classes(add='pv-tab-active' if selected else '', remove='' if selected else 'pv-tab-active')
                button.props['aria-pressed'] = pressed
                button.update()
        for key, view in self.views.items():
            visible = self.active and key == self.selected
            if view.root.visible != visible:
                view.root.set_visibility(visible)
            if getattr(view, 'active', None) != visible or not getattr(view, '_media_activated_once', False):
                view._media_activated_once = True
                view.set_active(visible)

    def apply_card_size(self, size):
        self._card_size = size
        for view in self.views.values():
            if hasattr(view, 'apply_card_size'):
                view.apply_card_size(size)

    def close(self):
        self.closed = True
        self.active = False
        for view in self.views.values():
            view.close()


class MediaDownloadView(MediaView):
    pass


class MediaLibraryView(MediaView):
    def __init__(self, services, **kwargs):
        super().__init__(services, library=True, **kwargs)

    def refresh_view_history(self):
        view = self.views.get('illustration')
        if view is not None:
            view.refresh_view_history()

    def open_saved_work(self, work_id, page=1):
        if not self.active or self.closed or 'illustration' not in self.views:
            return False
        self.select('illustration')
        return self.views['illustration'].open_saved_work(work_id, page)
