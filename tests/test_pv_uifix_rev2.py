"""Regression checks for the rev2 audit findings."""
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright
from nicegui import Client, ui

from pixivvault_nicegui.ui.theme import CSS
from pixivvault_nicegui.ui.automation_dialog import summaries
from pixivvault_nicegui.ui.scheduler_view import SchedulerView


@pytest.mark.parametrize('width', [1280, 1920, 2560])
@pytest.mark.parametrize('theme', ['body--light', 'body--dark'])
def test_field_focus_and_disabled_shell_controls(width, theme):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': width, 'height': 900})
        page.set_content(f'''<style>@layer quasar_importants {{.disabled {{opacity:.7!important}}}} {CSS}</style>
          <body class="{theme}"><div class="q-field q-input"><input class="q-field__native"></div></body>''')
        page.keyboard.press('Tab')
        field = page.locator('.q-field').evaluate('(e) => [getComputedStyle(e).outlineWidth, getComputedStyle(e).boxShadow]')
        inner = page.locator('input').evaluate('(e) => [getComputedStyle(e).outlineStyle, getComputedStyle(e).boxShadow]')
        assert field[0] == '2px' and field[1] == 'none'
        assert inner == ['none', 'none']
        browser.close()


@pytest.mark.parametrize('width', [1280, 1920, 2560])
@pytest.mark.parametrize('theme', ['body--light', 'body--dark'])
def test_disabled_shell_controls_are_visibly_marked(width, theme):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': width, 'height': 900})
        page.set_content(f'''<style>@layer quasar_importants {{.disabled {{opacity:.7!important}}}} {CSS}</style>
          <body class="{theme}"><button class="q-btn pv-hbtn">icon</button>
          <button class="q-btn pv-hbtn" disabled>icon</button>
          <div class="pv-nav"><button class="q-btn pv-tab">tab</button>
          <button class="q-btn pv-tab" disabled>tab</button></div></body>''')
        for selector in ('.pv-hbtn', '.pv-tab'):
            colors = page.locator(selector).evaluate_all('els => els.map(e => getComputedStyle(e).color)')
            ratios = page.evaluate('''colors => {
                const lum = c => {let n=c.match(/\\d+/g).slice(0,3).map(x => +x/255)
                  .map(x => x <= .04045 ? x/12.92 : ((x+.055)/1.055)**2.4);
                  return .2126*n[0]+.7152*n[1]+.0722*n[2]};
                const ratio = (a,b) => (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
                let [a,b]=colors.map(lum), bg=lum(getComputedStyle(document.body).backgroundColor);
                return [ratio(a,b),ratio(b,bg)]
            }''', colors)
            assert ratios[0] >= 1.5
            assert ratios[1] >= 3
        browser.close()


def test_recovery_without_preferences_reports_unavailable():
    services = SimpleNamespace(_request_retry=None, managed_schedule_runner=None,
        managed_scheduler=None, managed_downloads=None, profile_root='isolated', preferences=None)
    assert {item.state for item in summaries(services).values()} == {'利用不可'}


@pytest.mark.asyncio
async def test_recovery_scheduler_does_not_attempt_unavailable_initialization():
    calls = []
    def initialize():
        calls.append(True)
        raise RuntimeError('unavailable')
    services = SimpleNamespace(preferences=None, profile_root='isolated', managed_downloads=None,
        managed_scheduler=None, following_sync=None, enable_managed_scheduler=initialize)
    client = Client(ui.page('/_uifix_rev2_recovery'))
    try:
        with client:
            view = SchedulerView(services, hosted=True)
        view._detail_active = True
        await view.refresh()
        assert not calls
        assert '利用できません' in view.status.text
        assert 'pv-tone-b-error' not in view.status.classes
    finally:
        view.close()
        client.delete()
