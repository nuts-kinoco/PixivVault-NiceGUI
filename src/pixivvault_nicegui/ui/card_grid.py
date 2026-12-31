"""One NiceGUI element for a keyed Vue card list and its shared menu."""
from nicegui import ui

from .management_dialog import install_focus_recovery


class CardGrid(ui.element, component='card_grid.js'):
    def __init__(self, on_action):
        super().__init__()
        with self.parent_slot:
            progress_slot = ui.element('div').classes('pv-image-progress-anchor')
        # Keep the feedback outside the scrolling cards, immediately below the
        # scroll viewport, without reserving permanent space when idle.
        scroll = self.parent_slot.parent
        if 'pv-gallery-scroll' in scroll.classes or 'pv-tone-b-history-list' in scroll.classes:
            panel = scroll.parent_slot
            progress_slot.classes('pv-image-progress-footer')
            progress_slot.move(panel.parent, panel.children.index(scroll) + 1)
        self.props['progress_slot'] = progress_slot.html_id
        install_focus_recovery(self.client)
        self.props['cards'] = []
        self.props['render_epoch'] = 0
        self.props['grid_active'] = True
        self._action_context = None
        self._more_cell = None
        self.on('card-action', on_action)

    @property
    def render_epoch(self):
        return self.props['render_epoch']

    def publish(self, cards, *, action_fields=(), context=None):
        """Keep pending actions for an unchanged prefix, including tail append."""
        previous = self.props['cards']
        retired = ((bool(previous) and context != self._action_context)
                   or len(cards) < len(previous)
                   or any(old['work_id'] != new['work_id']
                          or any(old[field] != new[field] for field in action_fields)
                          for old, new in zip(previous, cards)))
        self._action_context = context
        if retired:
            self._retire_actions()
        if cards != previous:
            self.props['cards'] = cards
        return retired

    def set_active(self, active):
        active = bool(active)
        if self.props['grid_active'] == active:
            return False
        self.props['grid_active'] = active
        self._retire_actions()
        if self._more_cell is not None:
            self._more_cell._sync_enabled()
        return True

    def _retire_actions(self):
        self.props['render_epoch'] += 1

    def retry_failed_images(self):
        self.props['retry_epoch'] = self.props.get('retry_epoch', 0) + 1


class MoreCell:
    """Keep button updates out of the grid's card payload."""
    def __init__(self, grid):
        self.grid = grid
        grid._more_cell = self
        layout = grid.props.get('layout')
        library = layout == 'library-page'
        # Place the control in the CSS grid while keeping the server grid childless.
        with (
            grid.parent_slot,
            ui.teleport(f'#{grid.html_id} > .pv-more-anchor'),
            ui.element('div').classes('pv-more-cell') as self.cell,
        ):
            self.button = ui.button(
                'もっと見る', color=None if library else 'primary',
                icon='add_circle_outline' if library else None,
            ).props('no-caps')
            self.button.props('flat' if layout else 'outline')
            if library:
                self.cell.classes('pv-library-more')
                self.button.props('stack data-testid=library-more')
            if layout == 'bookmark':
                self.button.props('data-testid=bookmark-more')
            # Route via the grid so the event still carries its current epoch.
            self.button.on('click', js_handler=f"() => getElement({grid.id})?.send(null, 'more')")
        self.set_enabled(True)
        self.set_visibility(False)

    @property
    def visible(self):
        return self.cell.visible

    @property
    def enabled(self):
        return self._enabled

    @property
    def is_deleted(self):
        return self.grid.is_deleted

    def set_visibility(self, value):
        self.cell.set_visibility(value)

    def set_enabled(self, value):
        self._enabled = bool(value)
        self._sync_enabled()

    def _sync_enabled(self):
        self.button.set_enabled(self._enabled and self.grid.props['grid_active'])

    def set_text(self, value):
        self.button.set_text(value)

    def enable(self):
        self.set_enabled(True)

    def disable(self):
        self.set_enabled(False)
