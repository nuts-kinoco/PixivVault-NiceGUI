"""The global keyboard ring added for the audit must not restyle textareas or cards."""
import pytest

from pixivvault_nicegui.ui.theme import CSS


@pytest.mark.parametrize('markup, target', [
    ('<div class="q-field q-textarea"><textarea class="q-field__native" tabindex="0"></textarea></div>', 'textarea'),
    ('<div class="pv-card" role="button" tabindex="0" style="width:80px;height:80px">c</div>', '.pv-card'),
    ('<div class="pv-library-author-open" tabindex="0" style="width:80px;height:80px">a</div>', '.pv-library-author-open'),
])
def test_textarea_and_cards_get_no_second_ring(markup, target):
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as runner:
        try:
            browser = runner.chromium.launch()
        except playwright.Error as error:
            pytest.skip(f'no browser: {error}')
        page = browser.new_page()
        page.set_content(f'<style>:root{{--pv-primary:#0060c0;--pv-focus-ring-shadow:0 0 0 4px #888}}{CSS}</style>{markup}')
        page.keyboard.press('Tab')
        focused, shadow = page.locator(target).evaluate(
            '(e) => [document.activeElement === e, getComputedStyle(e).boxShadow]')
        browser.close()
    assert focused
    assert shadow == 'none' or '4px' not in shadow, shadow
