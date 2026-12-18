"""Opening focus in actual explicit application menus (no files or artwork)."""
from types import SimpleNamespace
import pytest

from test_f2_5_dialog_opening_focus import PORT, collect_opening, harness, page_for


def serve():
    from nicegui import app, ui
    from pixivvault_nicegui.ui.card_grid import CardGrid
    from pixivvault_nicegui.ui.ranking_card_menus import RankingCardMenus
    from pixivvault_nicegui.ui.saved_folder_button import SavedFolderButton
    from pixivvault_nicegui.ui.theme import CSS

    @app.get('/ready')
    def ready():
        return 'ok'

    def never(*_a, **_kw):
        raise AssertionError('only opening and closing the menu are in scope')

    @ui.page('/{kind}')
    def page(kind: str):
        ui.add_head_html('<style>' + CSS + '</style>')
        with ui.column().classes('pv-shell'), ui.column().classes('pv-content'):
            if kind == 'ranking':
                view = RankingCardMenus()
                view.active = True
                view.closed = False
                view.services = SimpleNamespace()
                view._build_hide_manager()
            elif kind == 'saved':
                SavedFolderButton(SimpleNamespace(
                    closed=False, closing=False, open_saved_folder=never,
                    saved_folder_choices=lambda: (SimpleNamespace(label='A', key='a'),
                                                  SimpleNamespace(label='B', key='b'))))
            else:
                grid = CardGrid(never).classes('pv-grid')
                grid.publish([dict(work_id='my-text-card', title='画像なし', author='作者', src=None,
                                   open_without_image=True, menu_id='my-grid-menu',
                                   menu=[dict(key='text', label='実行しない項目', testid='grid-text-menu-entry',
                                              enabled=True)])])

    ui.run(host='127.0.0.1', port=PORT, reload=False, show=False, favicon='data:,')


@pytest.fixture(scope='module')
def browser(tmp_path_factory):
    pytestmod = pytest.importorskip('playwright.sync_api')
    with harness(tmp_path_factory.mktemp('f2-5-menu-focus'), pytestmod, entry_file=__file__) as inst:
        yield inst


@pytest.mark.parametrize('kind,trigger,menu', [
    ('ranking', '[data-testid=ranking-hide-manage]', '[data-testid=ranking-hide-manage-menu]'),
    ('saved', '[data-testid=saved-folder-open]', '[data-testid=saved-folder-menu]'),
    ('grid', '[data-work-id=my-text-card]', '[data-testid=my-grid-menu]'),
])
@pytest.mark.parametrize('by', ['mouse', 'keyboard'])
def test_menu_has_focus_at_first_paint_without_activating_an_option(browser, kind, trigger, menu, by):
    with page_for(browser, '/' + kind) as page:
        collect_opening(page, menu)
        opener = page.locator(trigger)
        # Establish an actual opener focus origin. Bare mouse input can focus
        # Quasar's internal focus-helper span before it opens; a separate
        # baseline/fixed matrix verifies that behavior is unchanged.
        opener.focus()
        if by == 'mouse':
            opener.click(button='right' if kind == 'grid' else 'left')
        else:
            opener.press('Shift+F10' if kind == 'grid' else 'Enter')
        page.wait_for_function('window.openingFrames.length === 3')
        records = page.evaluate('window.openingFrames')
        assert all(frame['covered'] and frame['tag'] != 'BODY' for frame in records), records
        page.keyboard.press('Escape')
        page.locator(menu).wait_for(state='hidden')
        # Mouse activation can focus an internal focus-helper span inside
        # the same button. Keep exact origin for keyboard and disallow any
        # target outside the original control for either input.
        assert opener.evaluate('''(el, mouse) => el === document.activeElement ||
                              (mouse && el.contains(document.activeElement) &&
                               document.activeElement.classList.contains('q-focus-helper'))''',
                               by == 'mouse')


if __name__ == '__main__':
    serve()
