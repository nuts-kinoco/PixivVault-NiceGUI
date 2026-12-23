"""The requested setting must end up visible even when content above it arrives late."""
import pytest

from pixivvault_nicegui.ui.preferences_view import _reveal_control_js

PAGE = '''<div class=pv-preferences-content id=box style="height:560px;overflow:auto">
<div id=above style="height:100px"></div><div id=c1 tabindex=0 style="height:32px">switch</div>
<div style="height:1500px"></div></div>'''


@pytest.fixture
def page():
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as runner:
        try:
            browser = runner.chromium.launch()
        except playwright.Error as error:
            pytest.skip(f'no browser: {error}')
        page = browser.new_page(viewport={'width': 1200, 'height': 1000})
        page.set_content(PAGE)
        yield page
        browser.close()


@pytest.mark.parametrize('delay_ms', [50, 700, 2500, 8200])
def test_reveal_survives_content_growing_above_the_target(page, delay_ms):
    page.evaluate(_reveal_control_js('c1'))
    page.wait_for_timeout(delay_ms)
    page.evaluate("() => { document.getElementById('above').style.height = '3000px'; }")
    page.wait_for_timeout(1500)
    top, bottom, focused = page.evaluate(
        "() => { const r = document.getElementById('c1').getBoundingClientRect();"
        " return [r.top, r.bottom, document.activeElement.id === 'c1']; }")
    assert focused and top >= 0 and bottom <= 560 + 8, (top, bottom, focused)


@pytest.mark.parametrize('stop', ['key', 'removed'])
def test_deferred_reveal_tracks_resize_and_disconnects_both_observers(page, stop):
    page.evaluate("""() => {
        window.control = c1;
        control.remove();
        document.head.append(document.createElement('style'));
        window.active = new Set();
        window.originals = {MutationObserver, ResizeObserver};
        for (const name of Object.keys(originals)) {
            window[name] = class extends window[name] {
                observe(...args) { active.add(this); super.observe(...args); }
                disconnect() { active.delete(this); super.disconnect(); }
            };
        }
    }""")
    page.evaluate(_reveal_control_js('c1'))
    # Keep Playwright's own observers out of the control's lifetime measurements.
    page.evaluate('() => { Object.assign(window, originals); }')
    page.wait_for_function('active.size === 1', timeout=2000)
    page.evaluate('() => above.after(control)')
    page.wait_for_function('active.size === 2 && document.activeElement === control', timeout=2000)
    # CSSOM changes geometry without mutating any DOM attribute or node.
    page.evaluate("() => document.styleSheets[0].insertRule('#above {height:3000px !important}')")
    page.wait_for_function('box.scrollTop > 0 && control.getBoundingClientRect().bottom <= 568', timeout=2000)
    if stop == 'key':
        page.keyboard.press('Tab')
    else:
        page.evaluate('() => control.remove()')
    page.wait_for_function('active.size === 0', timeout=2000)
    page.evaluate("() => { above.after(control); box.scrollTop = 0; }")
    page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    assert page.evaluate('() => box.scrollTop === 0 && active.size === 0')
