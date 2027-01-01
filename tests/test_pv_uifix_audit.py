"""Visual contracts without personal data or artwork."""
import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, ui
from playwright.sync_api import sync_playwright

from pixivvault_nicegui.ui.theme import CSS
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
from pixivvault_nicegui.services import ApplicationServices
from test_ranking_ui import setup
from test_rev40_active_auth_header import fake_readiness_binding, status
from pixivvault_nicegui.auth_status import UNCHECKED, CHECKING


@pytest.mark.parametrize('width', [1280, 1920, 2560])
@pytest.mark.parametrize('theme', ['body--light', 'body--dark'])
def test_shared_focus_and_disabled_controls(width, theme):
    # Quasar imports these important rules in a named layer, like NiceGUI.
    quasar = '@layer quasar_importants {.no-outline {outline:0!important} .disabled {opacity:.7!important} .text-primary {color:#0096fa!important}}'
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': width, 'height': 900})
        page.set_content(f'''<style>{quasar}\n{CSS}</style><body class="{theme}">
            <button class="q-btn no-outline">Focus</button>
            <button class="q-btn text-primary disabled" disabled>Disabled</button>
            <button class="q-btn text-primary">Enabled</button>
            <a class="pv-library-author-open" href="#">Card</a></body>''')
        page.keyboard.press('Tab')
        focus = page.locator('button').first.evaluate('(e) => ({shadow:getComputedStyle(e).boxShadow, outline:getComputedStyle(e).outlineWidth})')
        assert '2px' in focus['shadow'] or focus['outline'] == '2px'
        disabled = page.locator('button').nth(1).evaluate('(e) => {let s=getComputedStyle(e); return [s.color,s.opacity]}')
        enabled = page.locator('button').nth(2).evaluate('(e) => getComputedStyle(e).color')
        muted = page.locator('button').nth(1).evaluate('(e) => getComputedStyle(e).getPropertyValue("--pv-muted").trim()')
        body_muted = page.locator('body').evaluate('(e) => getComputedStyle(e).getPropertyValue("--pv-muted").trim()')
        # The light theme pales disabled controls below ordinary secondary text.
        assert (muted != body_muted) == (theme == 'body--light')
        assert disabled[1] == '1' and disabled[0] != enabled
        assert disabled[0] == page.evaluate('(c) => {let e=document.createElement("span"); e.style.color=c; document.body.append(e); return getComputedStyle(e).color}', muted)
        contrasts = page.evaluate('''() => {
          const style = getComputedStyle(document.body);
          const luminance = c => {
            const n = c.match(/[\\da-f]{2}/gi).map(x => parseInt(x,16)/255)
              .map(x => x <= .04045 ? x/12.92 : ((x+.055)/1.055)**2.4);
            return .2126*n[0]+.7152*n[1]+.0722*n[2];
          };
          const contrast = (a,b) => {a=luminance(a); b=luminance(b); return (Math.max(a,b)+.05)/(Math.min(a,b)+.05)};
          return ['--pv-page','--pv-surface','--pv-raised'].map(bg =>
            [contrast(style.getPropertyValue('--pv-primary'),style.getPropertyValue(bg)),
             contrast(style.getPropertyValue('--pv-muted'),style.getPropertyValue(bg))]);
        }''')
        assert all(focus_ratio >= 3 and disabled_ratio >= 3 for focus_ratio, disabled_ratio in contrasts)
        page.locator('a').focus()
        assert page.locator('a').evaluate('(e) => getComputedStyle(e).outlineColor') == page.evaluate('() => {let e=document.createElement("span"); e.style.color="var(--pv-primary)"; document.body.append(e); return getComputedStyle(e).color}')
        browser.close()


def test_disabled_button_uses_muted_color():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(f'''<style>@layer quasar_importants {{ .disabled {{ opacity:.7!important }} .text-primary {{ color:#0096fa!important }} }} {CSS}</style>
          <button class="q-btn text-primary disabled" disabled>Disabled</button>''')
        assert page.locator('button').evaluate('(e) => getComputedStyle(e).opacity') == '1'
        browser.close()


@pytest.mark.asyncio
async def test_ranking_empty_state_names_visible_action():
    services, _, _ = setup()
    client = Client(ui.page('/_uifix_ranking'))
    try:
        with client:
            view = RankingView(services)
            assert view.fetch_button.text == '取得・更新'
            assert view.fetch_button.text in view.gallery.empty.text
            view.close()
    finally:
        client.delete()
        services.close()
        await asyncio.sleep(0)


def test_unconfigured_borrow_guidance_avoids_internal_terms():
    services = ApplicationServices(1)
    services.external_vault = SimpleNamespace(status=lambda: {}, ranking_preferences=lambda: {}, close=lambda: None)
    client = Client(ui.page('/_uifix_borrow'))
    try:
        with client:
            view = PersonalRankingView(services)
            view.availability(gate_status={}, observe_stop=False)
            assert view.access_notice.text == '借用アカウント検索を利用できません。設定を確認してください。'
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('raw', [UNCHECKED, CHECKING])
def test_offline_recovery_does_not_claim_settings_are_applying(monkeypatch, raw):
    binding, services = fake_readiness_binding(monkeypatch)
    binding._shared_event_services = None
    services.offline_profile_recovery = True
    projected = binding.presented_auth_status(services, raw)
    assert not projected.ok
    assert '未確認' in projected.text
    assert '反映中' not in projected.text


def test_offline_recovery_never_promotes_auth_or_hides_known_stop(monkeypatch):
    binding, services = fake_readiness_binding(monkeypatch)
    binding._shared_event_services = None
    services.offline_profile_recovery = True
    assert not binding.presented_auth_status(services, status()).ok
    stopped = binding.presented_auth_status(services, status('stopped', 429))
    assert not stopped.ok and '429' in stopped.text
