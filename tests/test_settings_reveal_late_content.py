"""The requested setting must end up visible even when content above it arrives late."""
import pytest

from pixivvault_nicegui.ui.preferences_view import _reveal_control_js

PAGE = '''<div class=pv-preferences-content id=box style="height:560px;overflow:auto">
<div id=above style="height:100px"></div><div id=c1 tabindex=0 style="height:32px">switch</div>
<div style="height:1500px"></div></div>'''


@pytest.mark.parametrize('delay_ms', [50, 700, 2500])
def test_reveal_survives_content_growing_above_the_target(delay_ms):
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as runner:
        try:
            browser = runner.chromium.launch()
        except playwright.Error as error:
            pytest.skip(f'no browser: {error}')
        page = browser.new_page(viewport={'width': 1200, 'height': 1000})
        page.set_content(PAGE)
        page.evaluate(_reveal_control_js('c1'))
        page.wait_for_timeout(delay_ms)
        page.evaluate("() => { document.getElementById('above').style.height = '3000px'; }")
        page.wait_for_timeout(1500)
        top, bottom, focused = page.evaluate(
            "() => { const r = document.getElementById('c1').getBoundingClientRect();"
            " return [r.top, r.bottom, document.activeElement.id === 'c1']; }")
        browser.close()
    assert focused and top >= 0 and bottom <= 560 + 8, (top, bottom, focused)
