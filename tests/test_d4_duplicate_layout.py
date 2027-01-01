from playwright.sync_api import sync_playwright

from pixivvault_nicegui.ui.theme import CSS


def test_duplicate_five_tiles_fit_at_medium_and_wrap_when_needed():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={'width': 1280, 'height': 800})
            page.set_content(
                '<style>.row{display:flex;flex-wrap:wrap}' + CSS + '</style>'
                '<div class="row pv-dedup-card-thumbnails" '
                'style="--pv-dedup-visible-tiles:5">'
                + '<div class="pv-dedup-tile" style="aspect-ratio:1"></div>' * 5 + '</div>'
            )
            grid = page.locator('.pv-dedup-card-thumbnails')
            # Five 144px thumbnails plus four 8px gaps need exactly 752px.
            for width, size, columns in [(752, 144, 5), (700, 144, 4), (752, 200, 3), (1100, 200, 5)]:
                grid.evaluate('''(e, [width, size]) => {
                    e.style.width = width + 'px';
                    e.style.setProperty('--pv-dedup-thumbnail-size', size + 'px');
                }''', [width, size])
                assert grid.evaluate('(e) => e.scrollWidth <= e.clientWidth')
                boxes = grid.locator('.pv-dedup-tile').evaluate_all(
                    'nodes => nodes.map(n => n.getBoundingClientRect().toJSON())')
                assert len(boxes) == 5
                assert all(b['width'] == b['height'] == size and b['bottom'] <= 800 for b in boxes)
                assert sum(b['top'] == boxes[0]['top'] for b in boxes) == columns
        finally:
            browser.close()
