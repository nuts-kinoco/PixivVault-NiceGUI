from playwright.sync_api import sync_playwright

from pixivvault_nicegui.ui.theme import CSS


def test_duplicate_five_anonymous_tiles_wrap_without_overflow():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={'width': 1280, 'height': 800})
            page.set_content(
                '<style>.row{display:flex;flex-wrap:wrap}' + CSS + '</style>'
                '<div class="row pv-dedup-card-thumbnails" '
                'style="width:700px;--pv-dedup-visible-tiles:5;--pv-dedup-thumbnail-size:100px">'
                + '<div class="pv-dedup-tile">&nbsp;</div>' * 5 + '</div>'
            )
            grid = page.locator('.pv-dedup-card-thumbnails')
            assert grid.evaluate('(e) => e.scrollWidth <= e.clientWidth')
            boxes = [page.locator('.pv-dedup-tile').nth(i).bounding_box() for i in range(5)]
            assert boxes[0]['y'] == boxes[2]['y']
            assert boxes[3]['y'] > boxes[0]['y']
            grid.evaluate('(e) => e.style.width = "1800px"')
            boxes = [page.locator('.pv-dedup-tile').nth(i).bounding_box() for i in range(5)]
            assert boxes[0]['y'] == boxes[4]['y']
        finally:
            browser.close()
