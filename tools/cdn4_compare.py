"""Run the bulk-screen comparison on S: with isolated loopback web apps."""

import argparse
from contextlib import closing
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import cdn4_fixture as fixture
from tools import p6_responsiveness as p6
from tools.check_library_calendar_slider_owned import deny_external_connections

PORTS = {'flet': 22944, 'nice': 22948}
CASES = ('ranking', 'recommend', 'author', 'bookmarks', 'library', 'saved')


def serve(args):
    counts = deny_external_connections()
    base = args.out
    wire = fixture.Wire(base, args.delay)
    port = args.port or PORTS[args.side]
    bookmark_ready = args.side == 'flet' or not args.bookmark_cache

    def evidence():
        return dict(wire.report(), denied=counts['denied'], bookmark_ready=bookmark_ready)

    if args.side == 'flet':
        import flet as ft
        import requests
        import webbrowser

        os.chdir(base / 'original')
        sys.path.insert(0, str(Path.cwd()))
        assert os.environ.get('PV_NO_BROWSER_COOKIES') == '1' and not Path('cookies.txt').exists()
        from database import Database
        from pixiv_client import PixivClient
        import gui

        requests.Session.get = lambda session, address, **kw: wire.flet(session, address, **kw)
        PixivClient.get_my_user_id = lambda *_: fixture.IDENTITY
        saved_thumbnail = PixivClient.get_thumbnail_base64_from_bytes

        def record_saved(self, data, key, *args, **kwargs):
            result = saved_thumbnail(self, data, key, *args, **kwargs)
            match = re.search(r'Bulk Work (\d+)\(\1\)_1\.jpg$', key)
            if match and result:
                with wire.lock:
                    wire.saved_images.add(match[1])
            return result

        PixivClient.get_thumbnail_base64_from_bytes = record_saved
        webbrowser.open = lambda *args, **kwargs: False
        from threading import Event, Thread
        tick = Event()

        def record():
            while not tick.wait(.05):
                target = base / 'flet-wire.json'
                temporary = target.with_suffix('.tmp')
                temporary.write_text(json.dumps(evidence()), encoding='utf-8')
                try:
                    temporary.replace(target)
                except PermissionError:
                    pass  # Windows reader may briefly hold the previous snapshot.

        Thread(target=record, daemon=True).start()
        db = Database()
        ft.run(lambda page: gui.main_window(page, db=db), assets_dir='assets',
               view=ft.AppView.WEB_BROWSER, host='127.0.0.1', port=port, no_cdn=True)
        return

    from nicegui import app, ui
    from pixivvault_nicegui.bootstrap import register_pages
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.native_startup import NativeProfileBinding
    from pixivvault_nicegui.preferences import PreferencesStore, RequestPreferences
    from pixivvault_nicegui.recommendation_acquisition import encode
    from pixivvault_nicegui.recommendation_state import RecommendationGroup, RecommendationPreferences, RecommendationWork
    from pixivvault_nicegui.request_policy import RequestAdmission, RequestRetryPolicy
    from pixivvault_nicegui.services import get_services

    # Reuse the same stop/owner fixtures as the isolated product regression tests.
    from test_fix_notice_round7_20261122 import linked_owners
    from test_fix_notice_round9_20261122 import guarded_reader

    for root in ('preferences', 'discovery', 'legacy-snapshots', 'owners', 'recommendation'):
        (base / root).mkdir(exist_ok=True)
    profile, shared, credentials = linked_owners(base / 'owners')
    with closing(PreferencesStore(base / 'preferences' / 'preferences.sqlite3')) as preferences:
        preferences.set_setting('local_tagger_path', str(base / 'no-model'))
        if args.image_concurrency is not None:
            preferences.set_setting('display_image_concurrency', str(args.image_concurrency))
    group = RecommendationGroup('bulk-added', 'bulk-added', tuple(
        RecommendationWork(str(wid), fixture.title(wid), '57', 'Bulk Remote', fixture.url(wid), 1, 0)
        for wid in range(740000, 740024)))
    with closing(RecommendationPreferences(base / 'recommendation')) as acquired:
        revision, _, _ = acquired.snapshot()
        acquired.store_acquisition({'cache': {'trend_added': [encode(group)]}, 'boosts': {},
                                    'added': [{'tag': group.key, 'display': group.title}]}, revision)
    with closing(NativeProfileStore(profile.root)) as store, guarded_reader(profile, shared, credentials, wire.nice) as reader:
        assert reader.verify_identity() == fixture.IDENTITY
        reader.set_request_admission(RequestAdmission(lambda: .6))
        reader.set_retry_policy(RequestRetryPolicy(lambda: RequestPreferences(.6, 3, 5)))
        binding = NativeProfileBinding(store, launch_snapshot=store.snapshot())
        binding.managed_network_stop_scope = profile
        binding.shared_network_stop_scope = shared
        binding._startup_extract_done = True
        register_pages(live_client=reader, library_readonly_db=base / 'library' / 'fixture.sqlite',
                       library_image_root=base / 'library' / 'Images', preferences_root=base / 'preferences',
                       discovery_root=base / 'discovery', legacy_copy_root=base / 'legacy-snapshots',
                       recommendation_preferences_root=base / 'recommendation',
                       managed_network_stop_scope=profile, shared_network_stop_scope=shared,
                       native_profile=binding, bookmark_account_id=fixture.IDENTITY)
        if args.bookmark_cache:
            services = get_services(app)

            async def seed_owned_bookmark_cache():
                nonlocal bookmark_ready
                await services.refresh_bookmark_cache(expected_account=fixture.IDENTITY)
                assert len(services.bookmark_remote_snapshot()) == fixture.BOOKMARKS
                bookmark_ready = True

            app.on_startup(seed_owned_bookmark_cache)
        app.get('/__bulk_wire')(evidence)
        ui.run(host='127.0.0.1', port=port, show=False, reload=False, native=False)


def measure(page, base, side, case, origin, *, decode_all=False):
    flet = side == 'flet'
    labels = {'ranking': 'ランキング', 'recommend': 'おすすめ', 'library': 'ライブラリ',
              'bookmarks': 'マイブックマーク'}
    def paint():
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')

    def tab(key):
        if flet:
            return page.get_by_role('button', name=labels[key], exact=True).first
        return page.get_by_test_id(f'tab-{key}')

    def visible_text(pattern):
        return page.get_by_text(pattern).filter(visible=True).first

    def author_card(number=None):
        if flet:
            label = 'Bulk Author ' if number is None else f'Bulk Author {number:03d}'
            return page.locator(f'flt-semantics[aria-label^="{label}"]').first
        cards = page.get_by_test_id('library-authors-scroll').get_by_test_id('library-author-open')
        if number is not None:
            cards = page.locator('.pv-library-author-card').filter(
                has=page.get_by_text(f'Bulk Author {number:03d}', exact=True)).get_by_test_id('library-author-open')
        return cards.first

    def counts():
        if flet:
            for _ in range(20):
                try:
                    return json.loads((base / 'flet-wire.json').read_text(encoding='utf-8'))
                except PermissionError:
                    time.sleep(.015)
            raise RuntimeError('fixture telemetry temporarily unavailable')
        with urlopen(origin + '__bulk_wire', timeout=3) as response:
            return json.load(response)

    def first_pixel():
        if not flet:
            screen = {'ranking': 'gallery-scroll', 'author': 'author-browse-overlay',
                      'recommend': 'recommend-view', 'bookmarks': 'bookmark-scroll',
                      'saved': 'library-pages-scroll'}[case]
            page.wait_for_function("""id => [...document.querySelectorAll(`[data-testid="${id}"] img`)].some(e => {
                const box = e.getBoundingClientRect();
                return e.complete && e.naturalWidth && e.currentSrc.includes('/media/') &&
                       e.getClientRects().length && box.bottom > 0 && box.top < innerHeight;
            })""", arg=screen, timeout=20000)
            return
        from PIL import Image
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            image = Image.open(io.BytesIO(page.screenshot(timeout=10000))).convert('RGB')
            image = image.resize((320, 200), Image.Resampling.NEAREST)
            pixels = getattr(image, 'get_flattened_data', image.getdata)()
            hits = sum(r < 48 and 98 < g < 122 and 179 < b < 209 for r, g, b in pixels)
            border = sum(210 < r < 247 and 203 < g < 239 and 15 < b < 50 for r, g, b in pixels)
            if hits >= 20 and border >= 10:
                return
        raise TimeoutError('synthetic thumbnail never painted')

    def more(scroll, *, testid=None):
        if flet:
            button = page.get_by_role('button', name='もっと見る', exact=True).or_(
                page.get_by_text('もっと見る', exact=True)).filter(visible=True).last
            page.mouse.move(610, 580)
            for _ in range(40):
                if button.is_visible():
                    break
                page.mouse.wheel(0, 700 if case == 'saved' else 10000)
                paint()
        else:
            parent = page.get_by_test_id(scroll).filter(visible=True).last
            button = (parent.get_by_test_id(testid) if testid else
                      parent.get_by_role('button', name='もっと見る', exact=True))
        button.click(timeout=8000)

    def drain(scroll, start, amount, *, saved=False, decode=False):
        expected = {str(number) for number in range(start, start + amount)}
        if not flet and (saved or decode):
            # Visible rows are lazy. Walk the real scroll viewport to request each row.
            viewport = page.get_by_test_id(scroll).filter(visible=True).last
            viewport.evaluate('e => {e.scrollTop=0;}')
            dimensions = viewport.evaluate('e => [e.clientHeight, e.scrollHeight]')
            step = max(120, int(dimensions[0] * .85))
            for y in range(0, dimensions[1] + step, step):
                viewport.evaluate('(e,y) => {e.scrollTop=y;}', y)
                paint()
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if not flet and (saved or decode):
                seen = viewport.locator('img').evaluate_all("""images => images
                    .filter(e => e.complete && e.naturalWidth)
                    .map(e => e.closest('[data-work-id]')?.dataset.workId?.split('/')[0])""")
            else:
                seen = counts()['saved_images' if saved else 'images']
            if expected.issubset(seen):
                paint()
                return len(expected)
            page.wait_for_timeout(50)
        raise TimeoutError(f'expected {amount} thumbnails, saw {len(expected.intersection(seen))}')

    if case in ('bookmarks', 'saved'):
        tab('library').click()
        author_card(0 if case == 'saved' else None).wait_for(timeout=15000)
        paint()
    if case == 'author':
        tab('recommend').click()
        card = visible_text(re.compile(fixture.title(fixture.RECOMMEND_FIRST)))
        card.wait_for(timeout=25000)
        if flet:
            card = page.get_by_role('button').filter(has_text=fixture.title(fixture.RECOMMEND_FIRST)).first
            card.click(button='right')
            author = page.get_by_role('menuitem', name='作者の作品一覧へ飛ぶ')
        else:
            card = page.get_by_test_id(f'recommend-open-superlike-{fixture.RECOMMEND_FIRST}')
            card.click(button='right')
            author = page.get_by_test_id(f'recommend-author-superlike-{fixture.RECOMMEND_FIRST}')
        action = author.click
    elif case == 'saved':
        action = author_card(0).click
    else:
        action = tab(case).click

    start_time = time.perf_counter()
    result = {}
    actions = []
    more_started = None
    try:
        action()
        if case == 'library':
            author_card().wait_for(timeout=35000)
        elif case == 'author':
            visible_text(re.compile(r'50 / 300\s?件')).wait_for(timeout=25000)
            first_pixel()
        else:
            if case == 'saved':
                visible_text(re.compile('の作品 300 件・画像 300 枚')).wait_for(timeout=20000)
            elif case == 'bookmarks':
                visible_text(re.compile('250 件中 50 件を表示')).wait_for(timeout=20000)
            first_pixel()
        paint()
        result['first_ms'] = 1000 * (time.perf_counter() - start_time)

        if case == 'ranking':
            if not flet:
                page.evaluate("""() => {
                    window.bulkMoreAcknowledgements = [];
                    document.querySelector('[data-testid=gallery-scroll]').addEventListener('click', event => {
                        const button = event.target.closest('button');
                        if (button?.textContent.trim() !== 'もっと見る') return;
                        const acknowledgement = new MutationObserver(() => {
                            if (!button.textContent.includes('読み込み中')) return;
                            acknowledgement.disconnect();
                            requestAnimationFrame(() =>
                                window.bulkMoreAcknowledgements.push(performance.now() - event.timeStamp));
                        });
                        acknowledgement.observe(button, {childList:true, characterData:true, subtree:true});
                    }, {capture:true});
                }""")
            for number in (50, 100, 150, 200):
                visible_text(re.compile(rf'(?:取得時刻: .*\s| · ){number}\s?件')).wait_for(timeout=20000)
                if more_started is not None:
                    actions.append((more_started, time.perf_counter()))
                if number < 200:
                    more_started = time.perf_counter()
                    more('gallery-scroll')
            result['items'] = 200
            if not flet:
                acknowledgements = page.evaluate('window.bulkMoreAcknowledgements')
                if len(acknowledgements) != len(actions):
                    raise RuntimeError(f'expected {len(actions)} acknowledgements, saw {len(acknowledgements)}')
                result['more_ack_ms'] = acknowledgements
            result['cards_ms'] = 1000 * (time.perf_counter() - start_time)
            result['image_count'] = drain('gallery-scroll', fixture.RANK_FIRST, fixture.RANK)
        elif case in ('author', 'saved', 'bookmarks'):
            if case == 'bookmarks':
                amount, scroll, button = fixture.BOOKMARKS, 'bookmark-scroll', 'bookmark-more'
            elif case == 'author':
                amount, scroll, button = fixture.AUTHOR, 'gallery-scroll', None
            else:
                amount, scroll, button = fixture.SAVED, 'library-pages-scroll', 'library-more'
            for number in range(50, amount + 1, 50):
                pattern = (rf'{amount} 件中 {number} 件を表示|{amount} 件 / 全 {amount} 件' if case == 'bookmarks'
                           else rf'{number} / {amount} (?:件|枚)')
                if flet and case == 'saved':
                    # Flet has a total heading but no counter for the displayed
                    # slice. Wait for that slice's product thumbnail work.
                    drain(scroll, fixture.SAVED_FIRST, number, saved=True)
                else:
                    visible_text(re.compile(pattern)).wait_for(timeout=20000)
                if more_started is not None:
                    actions.append((more_started, time.perf_counter()))
                if number < amount:
                    more_started = time.perf_counter()
                    more(scroll, testid=button)
            result['items'] = amount
            result['cards_ms'] = 1000 * (time.perf_counter() - start_time)
            if case == 'saved':
                result['image_count'] = drain(scroll, fixture.SAVED_FIRST, amount, saved=True)
            else:
                result['image_count'] = drain(scroll, fixture.AUTHOR_FIRST if case == 'author' else fixture.BOOKMARK_FIRST, amount)
        elif case == 'library':
            visible_text(re.compile(r'全\s*400\s*(人|作者)')).wait_for(timeout=35000)
            result['items'], result['initial_cards'] = fixture.AUTHORS, 50
        elif case == 'recommend':
            shelves = dict(superlike=700000, trend_added=740000, certain=710000, boosted=720000)
            if flet:
                visible_text(re.compile('^傾向$')).wait_for(timeout=15000)
                result['sections'] = ['trend']
                for number in shelves.values():
                    visible_text(re.compile(fixture.title(number))).wait_for(timeout=15000)
                    result['sections'].append(number)
            else:
                page.get_by_test_id('recommend-trend-pill-0').wait_for(timeout=15000)
                for kind in shelves:
                    section = page.get_by_test_id(f'recommend-section-{kind}')
                    section.locator('.pv-recommend-tile').nth(11).wait_for(timeout=15000)
                    section.locator('.pv-recommend-tile').nth(11).scroll_into_view_if_needed()
                    paint()
                result['sections'] = ['trend', *shelves]
            result['cards_ms'] = 1000 * (time.perf_counter() - start_time)
            expected = {str(number) for first in shelves.values() for number in range(first, first + 12)}
            deadline = time.monotonic() + 15
            while True:
                images = expected.intersection(counts()['images'])
                if images == expected:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'expected {len(expected)} shelf images, saw {len(images)}')
                page.wait_for_timeout(50)
            result['image_count'] = len(images)
        paint()
        completed = time.perf_counter()
        result['complete_ms'] = 1000 * (completed - start_time)
        result['more_ms'] = [1000 * (shown - clicked) for clicked, shown in actions]
        if case in ('ranking', 'author', 'bookmarks'):
            first, amount, viewport = {
                'ranking': (fixture.RANK_FIRST, fixture.RANK, 'gallery-scroll'),
                'author': (fixture.AUTHOR_FIRST, fixture.AUTHOR, 'gallery-scroll'),
                'bookmarks': (fixture.BOOKMARK_FIRST, fixture.BOOKMARKS, 'bookmark-scroll'),
            }[case]
            trace = counts()
            ids = [str(number) for number in range(first, first + amount)]
            result['first_cdn_send_ms'] = 1000 * (min(trace['image_started'][wid] for wid in ids) - start_time)
            result['last_cdn_response_ms'] = 1000 * (max(trace['image_completed'][wid] for wid in ids) - start_time)
            if decode_all and not flet:
                drain(viewport, first, amount, decode=True)
                result['decoded_ms'] = 1000 * (time.perf_counter() - start_time)
    except Exception as error:
        result['error'] = str(error).splitlines()[0]
        result['elapsed_at_error_ms'] = 1000 * (time.perf_counter() - start_time)
        (base / f'{side}-{case}-dom.json').write_text(json.dumps(page.evaluate("""() => [...document.querySelectorAll('flt-semantics')]
              .map(e => [e.getAttribute('role'), e.getAttribute('aria-label'), e.textContent.slice(0, 150)]) || []"""),
              ensure_ascii=False), encoding='utf-8')
        if not flet:
            (base / f'{side}-{case}-dom.txt').write_text(page.locator('body').inner_text(), encoding='utf-8')
        page.screenshot(path=base / f'{side}-{case}.png', timeout=10000)
    wire = counts()
    result['operation_peak'] = wire['case_peak'].get(case, 0)
    if 'complete_ms' in result:
        timing = wire['api_timing']
        result['api_timing_ms'] = [
            {'kind': kind, 'start': 1000 * (started - start_time), 'duration': 1000 * (ended - started)}
            for kind, started, ended in timing if start_time <= started <= completed
        ]
        api_kind = {'ranking': 'ranking', 'author': 'author_batch'}.get(case)
        result['more_to_api_ms'] = [
            1000 * (min(sends) - clicked)
            for clicked, shown in actions if (sends := [
                started for kind, started, _ in timing if clicked <= started <= shown and kind == api_kind
            ])
        ]
    return dict(result, wire=wire)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--delay', type=int, choices=(40, 300), required=True)
    parser.add_argument('--side', choices=PORTS)
    parser.add_argument('--image-concurrency', type=int, choices=(8, 9, 10))
    parser.add_argument('--port', type=int)
    parser.add_argument('--case', action='append', choices=CASES)
    parser.add_argument('--bookmark-cache', action='store_true')
    parser.add_argument('--decode-all', action='store_true')
    parser.add_argument('--nice-source', type=Path, default=ROOT / 'src')
    parser.add_argument('--serve', action='store_true')
    args = parser.parse_args()
    args.out = base = args.out.resolve()
    args.nice_source = args.nice_source.resolve()
    if base.drive.upper() != 'S:' or args.nice_source.drive.upper() != 'S:':
        parser.error('output and candidate source must stay on S:')
    if args.port and args.side is None:
        parser.error('--port requires --side')
    if args.serve:
        return serve(args)

    from playwright.sync_api import sync_playwright

    deny_external_connections()
    base.mkdir(parents=True)
    env = p6.isolated_environment(base)
    env['PYTHONPATH'] = os.pathsep.join(map(str, (args.nice_source, ROOT, ROOT / 'tests')))
    env['NICEGUI_STORAGE_PATH'] = str(base / 'nicegui')
    database = fixture.seed(base)
    sides = (args.side,) if args.side is not None else ('flet', 'nice')
    original_revision = p6.git(p6.ORIGINAL, 'rev-parse', 'HEAD').decode().strip()
    nice_revision = p6.git(ROOT, 'rev-parse', 'HEAD').decode().strip()
    (base / 'revisions.json').write_text(json.dumps(dict(flet=original_revision, nice_head=nice_revision,
                                                       nice_source=str(args.nice_source)), indent=2))
    if 'flet' in sides:
        original = base / 'original'
        original.mkdir()
        assert p6.original_copy(original) == original_revision
        shutil.copyfile(database, original / 'fixture.sqlite')
        env.update(PIXIVVAULT_DB_PATH=str(original / 'fixture.sqlite'), PV_NO_BROWSER_COOKIES='1', PV_NO_TRAY='1',
                   FLET_SERVER_IP='127.0.0.1')
    incomplete = False
    for side in sides:
        python = p6.ORIGINAL_PYTHON if side == 'flet' else sys.executable
        command = [str(python), '-B', __file__, '--serve', '--out', str(base), '--side', side, '--delay', str(args.delay)]
        if args.bookmark_cache:
            command.append('--bookmark-cache')
        if args.image_concurrency is not None:
            command.extend(('--image-concurrency', str(args.image_concurrency)))
        if args.port is not None:
            command.extend(('--port', str(args.port)))
        with p6.server(base, side, command, base, env, args.port or PORTS[side]) as origin, sync_playwright() as runtime:
            if side == 'nice' and args.bookmark_cache:
                deadline = time.monotonic() + 25
                while True:
                    with urlopen(origin + '__bulk_wire', timeout=3) as response:
                        if json.load(response)['bookmark_ready']:
                            break
                    if time.monotonic() >= deadline:
                        raise TimeoutError('the generated bookmark cache was not ready')
                    time.sleep(.05)
            browser = runtime.chromium.launch(headless=True, env=env, args=['--proxy-server=http://127.0.0.1:1',
                '--disable-background-networking', '--disable-component-update', '--disable-gpu', '--use-angle=swiftshader'])
            try:
                for case in args.case or CASES:
                    context = browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block')
                    denied = []
                    def route(request):
                        if request.request.url.startswith(origin) or request.request.url.startswith('data:'):
                            request.continue_()
                        else:
                            denied.append(1)
                            request.abort()
                    context.route('**/*', route)
                    context.route_web_socket('**/*', lambda route: route.connect_to_server() if
                                              route.url.startswith('ws' + origin[4:]) else route.close())
                    try:
                        page = context.new_page()
                        page.goto(origin, timeout=45000)
                        if side == 'flet':
                            page.locator('flt-semantics-placeholder').evaluate('e => e.click()', timeout=30000)
                        else:
                            page.wait_for_function('window.did_handshake === true', timeout=30000)
                        result = measure(page, base, side, case, origin, decode_all=args.decode_all)
                    except Exception as error:
                        result = {'setup_error': str(error).splitlines()[0]}
                        if not page.is_closed():
                            (base / f'{side}-{case}-setup.txt').write_text(page.locator('body').inner_text(), encoding='utf-8')
                    finally:
                        context.close()
                    result.update(case=case, side=side, delay_ms=args.delay, blocked_browser=len(denied))
                    if side == 'nice':
                        result['image_concurrency'] = args.image_concurrency
                    incomplete |= 'complete_ms' not in result
                    with (base / 'measurements.jsonl').open('a', encoding='utf-8') as out:
                        out.write(json.dumps(result, ensure_ascii=False) + '\n')
                    print({key: value for key, value in result.items() if key != 'wire'}, flush=True)
            finally:
                browser.close()
    return int(incomplete)


if __name__ == '__main__':
    raise SystemExit(main())
