"""Exercise the actual candidate popover with a minimal, image-free DOM."""
from pathlib import Path

import pytest

from test_f2_5_dialog_opening_focus import browser, page_for  # noqa: F401


@pytest.mark.parametrize('dismiss', ['escape', 'outside', 'outside-control', 'select'])
def test_candidate_popover_returns_to_trigger(browser, dismiss):
    with page_for(browser, '/implicit') as page:
        page.evaluate('''() => {
            const box = document.createElement('div');
            box.className = 'pv-candidates-box';
            box.style.width = '150px';
            box.innerHTML = `
                <div class="pv-candidate-row" style="display:flex">
                  <button data-candidate-index="0" style="width:100px;flex:none">one</button>
                  <button data-candidate-index="1" style="width:100px;flex:none">two</button>
                </div>
                <button class="pv-candidate-more" aria-expanded="false" hidden><span class="pv-candidate-count"></span></button>
                <div class="pv-candidate-menu" popover="manual" hidden>
                  <button data-candidate-index="0">one</button>
                  <button data-candidate-index="1">two</button>
                </div>`;
            document.body.append(box);
        }''')
        script = Path(__file__).resolve().parents[1] / 'src/pixivvault_nicegui/ui/candidate_tags.js'
        page.add_script_tag(content=script.read_text(encoding='utf-8'))
        opener = page.locator('.pv-candidate-more')
        opener.wait_for(state='visible')
        opener.click()
        menu = page.locator('.pv-candidate-menu')
        menu.wait_for(state='visible')
        item = menu.locator('[data-candidate-index]:visible').first
        item.focus()
        if dismiss == 'escape':
            page.keyboard.press('Escape')
        elif dismiss == 'outside':
            page.mouse.click(1200, 700)
        elif dismiss == 'outside-control':
            page.get_by_test_id('elsewhere').click()
        else:
            item.click()
        menu.wait_for(state='hidden')
        target = 'elsewhere' if dismiss == 'outside-control' else None
        page.wait_for_function("""target => target ? document.activeElement?.dataset.testid === target :
            document.activeElement?.classList.contains('pv-candidate-more')""", arg=target)
