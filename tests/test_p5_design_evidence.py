from PIL import Image
import pytest

from tools.p5_design_evidence import PROFILES, SCREENS, compose, selected_screens


@pytest.fixture(scope='module')
def design_browser():
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as runner, runner.chromium.launch(
        channel='chromium', headless=True,
        args=['--disable-background-networking', '--disable-component-update',
              '--proxy-server=http://127.0.0.1:1', '--host-resolver-rules=MAP * ~NOTFOUND'],
    ) as browser:
        yield browser


@pytest.fixture
def design_page(design_browser):
    from pixivvault_nicegui.ui.theme import CSS

    page = design_browser.new_page(viewport={'width': 1280, 'height': 800})
    page.route('**/*', lambda route: route.abort())
    page.add_style_tag(content=CSS)
    try:
        yield page
    finally:
        page.close()


def test_settings_expansion_uses_original_serif_heading(design_page):
    from tools.p5_design_evidence import audit_port

    design_page.evaluate("""() => document.body.innerHTML = `
        <div class="pv-settings-expansion">
          <div class="q-expansion-item__container">
            <div class="q-item"><div class="q-item__label">画像解析・GPU</div></div>
            <div class="q-expansion-item__content"><div class="q-item__label">本文</div></div>
          </div>
        </div>`""")
    audit = audit_port(design_page)
    headings = {item['text']: item for item in audit['text']}
    assert 'Yu Mincho' in headings['画像解析・GPU']['font']
    assert headings['画像解析・GPU']['serif']
    assert not headings['本文']['serif']


def test_nav_sample_uses_the_fill_and_skips_an_obscured_tab(design_page, tmp_path, monkeypatch):
    from tools import p5_design_evidence as design

    design_page.evaluate("""() => document.body.innerHTML = `
        <div class="pv-shell">
          <div class="pv-title">PixivVault</div>
          <div class="pv-conn-row"></div>
          <nav class="pv-nav">
            <button class="q-btn pv-tab pv-tab-active" data-testid="tab-queue" style="position:relative">
              <span style="position:absolute;top:2px;left:45%;width:10%;height:6px;background:red"></span>
            </button>
          </nav>
          <main class="pv-content"></main>
        </div>`""")
    monkeypatch.setattr(design, 'navigate_port', lambda *_args, **_kwargs: None)
    path = tmp_path / 'port.png'
    visible = design.capture_view(design_page, 'queue', 'port', path, {}, 'normal')
    assert visible['active_tab_pixel'] == '#232b34'
    design_page.evaluate("""() => document.body.insertAdjacentHTML('beforeend',
        '<div style="position:fixed;inset:0;background:#0008;z-index:100"></div>')""")
    obscured = design.capture_view(design_page, 'metadata', 'port', path, {}, 'normal')
    assert obscured.get('active_tab_pixel') is None
    assert not any('selected tab' in flag for flag in design.mechanics({'port': obscured}, 'dark', 'metadata'))
    obscured['shell']['tabs'][0]['bg'] = 'rgb(255, 0, 0)'
    assert 'selected tab background' in design.mechanics({'port': obscured}, 'dark', 'metadata')


@pytest.mark.parametrize(('theme', 'ground', 'foreground'), [
    ('dark', '#232b34', '#a1cafd'),
    ('light', '#e1e7f1', '#36618e'),
])
def test_selected_nav_colors_match_original_capture(design_page, theme, ground, foreground):
    from tools.shell_measure import hexcolor

    colors = design_page.evaluate("""theme => {
      document.body.className = 'body--' + theme;
      document.body.innerHTML = '<nav class="pv-nav"><button class="q-btn pv-tab pv-tab-active">キュー</button></nav>';
      const style = getComputedStyle(document.querySelector('.pv-tab-active'));
      return [style.backgroundColor, style.color];
    }""", theme)
    assert [hexcolor(c) for c in colors] == [ground, foreground]


def test_recommendation_card_rows_exclude_the_shelf_heading(design_page):
    from tools.p5_design_evidence import audit_port

    design_page.evaluate("""() => document.body.innerHTML = `
        <section data-testid="recommend-view">
          <div class="pv-recommend-shelf pv-grid">
            <div class="pv-card-title">棚の見出し</div>
            <div class="pv-card-meta"><div class="pv-card-title">作品名</div></div>
          </div>
        </section>`""")
    assert audit_port(design_page)['display_contract']['single_line_cards'] is True
    design_page.locator('.pv-card-meta .pv-card-title').evaluate(
        "(el) => { el.style.whiteSpace = 'normal'; el.style.webkitLineClamp = '2'; }")
    assert audit_port(design_page)['display_contract']['single_line_cards'] is False


def test_ranking_clamp_requires_a_recoverable_full_title(design_page):
    from tools.p5_design_evidence import audit_port

    title = '長い作品名を原寸で表示する' * 20
    design_page.evaluate("""title => {
      document.body.innerHTML = `<section class="pv-ranking-view">
        <div class="pv-grid"><div class="pv-card-meta">
          <div class="pv-card-title" style="width:100px"></div>
        </div></div></section>`;
      const card = document.querySelector('.pv-card-title');
      card.textContent = title;
      card.title = title;
    }""", title)
    audit = audit_port(design_page)
    assert not audit['clipped']
    assert audit['ellipses']
    design_page.locator('.pv-card-title').evaluate("(el) => { el.style.maxHeight = '10px'; }")
    assert audit_port(design_page)['clipped']
    design_page.locator('.pv-card-title').evaluate("(el) => { el.style.maxHeight = ''; }")
    design_page.locator('.pv-card-title').evaluate("(el) => el.removeAttribute('title')")
    audit = audit_port(design_page)
    assert audit['clipped']


def test_default_tour_excludes_download_and_keeps_explicit_replay():
    assert 'download' not in selected_screens(None, include_download=False)
    assert set(selected_screens(None, include_download=True)) == set(SCREENS)
    with pytest.raises(ValueError, match='include-download'):
        selected_screens(['download'], include_download=False)
    assert selected_screens(['download'], include_download=True) == ['download']
    assert PROFILES == ('normal', 'empty', 'long')


def test_comparison_keeps_native_pixel_sizes_and_order(tmp_path):
    left = tmp_path / 'left.png'
    right = tmp_path / 'right.png'
    comparison = tmp_path / 'comparison.png'
    Image.new('RGB', (1280, 800), '#111418').save(left)
    Image.new('RGB', (1280, 800), '#222222').save(right)
    compose(left, right, comparison, (1280, 800))
    with Image.open(comparison) as result:
        assert result.size == (2560, 800)
        assert result.getpixel((1279, 799)) == (17, 20, 24)
        assert result.getpixel((1280, 0)) == (34, 34, 34)
    with pytest.raises(ValueError, match='1280'):
        compose(left, right, comparison, (1920 - 1, 1080))


@pytest.mark.parametrize('profile, expected_count', [('empty', 0), ('normal', 4), ('long', 4)])
def test_download_fixture_uses_equivalent_following_data(tmp_path, profile, expected_count):
    import json
    import sqlite3

    from pixivvault_nicegui.following_sync import FollowingSyncStore
    from tools.p5_design_evidence import seed_profile

    source = tmp_path / 'original'
    source.mkdir()
    product = tmp_path / 'port'
    seed_profile(product, source, profile)
    fixture = json.loads((product / 'fixture.json').read_text(encoding='utf-8'))
    with sqlite3.connect(source / 'p5-synthetic.sqlite') as conn:
        original = conn.execute(
            'SELECT user_id, name, is_favorite FROM following_users ORDER BY follow_order'
        ).fetchall()
    assert len(original) == expected_count
    store = FollowingSyncStore(product / 'following')
    try:
        rows = store.snapshot(fixture['account_id']).following
        assert [(r.user_id, r.name, r.is_favorite) for r in rows] == original
    finally:
        store.close()
    if original:
        assert [row[2] for row in original] == [0, 1, 0, 0]
        assert (len(original[0][1]) > 100) == (profile == 'long')
