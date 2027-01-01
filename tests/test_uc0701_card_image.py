"""UC-0701: render the shared UI thumbnail without any work, URL or image asset.

Run standalone (no application or conftest imports):
  python tests/test_uc0701_card_image.py
"""
import re
import unittest
from importlib.util import find_spec
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ModuleNotFoundError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, 'Playwright UI test dependency unavailable')
class ThumbnailInput(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.source = (root / 'src/pixivvault_nicegui/ui/card_grid.js').read_text('utf-8')
        static = Path(find_spec('nicegui').origin).parent / 'static'
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(headless=True, args=[
            '--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'])
        cls.addClassCleanup(cls.browser.close)
        cls.vue = (static / 'vue.esm-browser.prod.js').read_text('utf-8')

    def setUp(self):
        context = self.browser.new_context(service_workers='block', offline=True)
        self.addCleanup(context.close)
        self.requests = []
        context.route('**/*', lambda route: (self.requests.append(route.request.url), route.abort()))
        self.page = context.new_page()
        self.page.set_content('<main id="app"></main>')
        self.page.evaluate("""async js => {
            const u = URL.createObjectURL(new Blob([js], {type:'text/javascript'}));
            try { window.Vue = await import(u); } finally { URL.revokeObjectURL(u); }
        }""", self.vue)
        self.page.add_script_tag(content=self.source.replace('export default {', 'window.Grid = {', 1))
        recommend = self.source.split("layout === 'recommend'", 1)[1]
        opener = re.search(r'<div class="pv-card pv-focus-ring[^>]*>', recommend).group()
        bindings = ' '.join(re.findall(r'@(?:click|keydown)="[^"]+"', opener))
        self.assertTrue(bindings)
        self.page.evaluate("""bindings => {
            window.actions = [];
            Vue.createApp({
                components: {Thumb: Grid.components.PvCardThumbnail},
                provide: {observeThumbnail: () => ({dispose(){}, update(){}})},
                setup: () => ({card: null}),
                methods: {openCard(){actions.push('open')}, onKey: Grid.methods.onKey,
                          contextMenu(){actions.push('menu')}},
                template: '<div tabindex="0" role="button" ' + bindings + '><thumb /></div>',
            }).mount('#app');
        }""", bindings)
        self.image = self.page.locator('img')
        self.button = self.page.get_by_role('button')
        self.assertEqual(self.image.count(), 1)
        self.assertIsNone(self.image.get_attribute('src'))

    def tearDown(self):
        self.assertEqual(self.requests, [])

    def test_no_native_image_drag(self):
        self.assertFalse(self.image.evaluate('img => img.draggable'))

    def test_dragstart_cancelled_only_on_image(self):
        dispatch = """el => !el.dispatchEvent(new DragEvent('dragstart', {bubbles:true,cancelable:true}))"""
        self.assertTrue(self.image.evaluate(dispatch))
        self.assertFalse(self.button.evaluate(dispatch))

    def test_image_click_reaches_opener(self):
        self.image.dispatch_event('click')
        self.assertEqual(self.page.evaluate('actions'), ['open'])

    def test_enter_reaches_opener(self):
        self.button.press('Enter')
        self.assertEqual(self.page.evaluate('actions'), ['open'])

    def test_space_reaches_opener(self):
        self.button.press('Space')
        self.assertEqual(self.page.evaluate('actions'), ['open'])

    def test_keyboard_context_menu(self):
        self.button.press('Shift+F10')
        self.assertEqual(self.page.evaluate('actions'), ['menu'])

    def test_focus_and_non_activation_key(self):
        self.button.focus()
        self.button.press('ArrowDown')
        self.assertTrue(self.button.evaluate('el => el === document.activeElement'))
        self.assertEqual(self.page.evaluate('actions'), [])

    def test_all_five_layout_branches_share_thumbnail(self):
        sections = re.split(r'<template v-(?:else-)?if="layout === \'(?:library-author|library-page|bookmark|recommend)\'">', self.source)
        self.assertEqual(len(sections), 5)
        sections = sections[1:4] + sections[4].split('<template v-else>', 1)
        self.assertEqual([s.count('<pv-card-thumbnail ') for s in sections], [1] * 5)
        self.assertEqual(self.source.count('<img '), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
