"""Compare the Flet and NiceGUI web UIs using the same isolated library and learning images."""

import argparse
import io
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
ORIGINAL = Path('S:/Projects/PixivVault')
ORIGINAL_PYTHON = Path.home() / 'miniconda3/envs/stenv/python.exe'
ORIGINAL_PORT, NICE_PORT = 22630, 22640
WORKS, AUTHORS, LEARNING, EXTRA_PAGES = 2000, 200, 60, 24
CASES = ('learning', 'library_display', 'library_scroll', 'library_search', 'viewer_next')
OFFLINE_CASES = ('learning', 'library_search', 'viewer_next', 'recommend', 'bookmarks')
PRIMARY_CASES = ('startup', 'tab_download', 'tab_queue', 'tab_failed', 'tab_dedup',
                 'tab_learning', 'tab_library', 'ranking', 'tab_personal', 'backup_history', 'view_history',
                 'settings', 'viewer_open', 'viewer_burst')


def color(number, page=0):
    return ((number * 37 + page * 17) % 180 + 50, (number * 13 + page * 83) % 180 + 50,
            (number * 53 + page * 31) % 180 + 50)


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def original_copy(base):
    revision = git(ORIGINAL, 'rev-parse', 'HEAD').decode().strip()
    names = [name for name in git(ORIGINAL, 'ls-tree', '-r', '--name-only', 'HEAD').decode().splitlines()
             if name.startswith('assets/') or (name.endswith('.py') and
                (name.count('/') == 0 or name.startswith('tools/') and name.count('/') == 1))]
    raw = git(ORIGINAL, 'archive', '--format=zip', revision, '--', *names)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        archive.extractall(base)
    for name in ('main', 'pixiv_client'):
        patch = (ROOT / f'tools/original_run/patch_{name}.py.diff').read_text(encoding='utf-8')
        _, index, _, _, *hunks = patch.splitlines()
        old = index.split()[1].split('..')[0]
        relative = f'{name}.py'
        if not git(ORIGINAL, 'rev-parse', f'{revision}:{relative}').decode().startswith(old):
            raise RuntimeError(f'{name} upstream isolation patch requires review')
        (base / relative).write_bytes(git(ORIGINAL, 'show', f'{revision}:{relative}'))
        normalized = '\n'.join([f'diff --git a/{relative} b/{relative}', index,
                               f'--- a/{relative}', f'+++ b/{relative}', *hunks, ''])
        subprocess.run(['git', 'apply', '--no-index', '--whitespace=nowarn'], cwd=base,
                       input=normalized.encode(), check=True)
    return revision


def isolated_environment(base):
    env = dict(os.environ, PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / 'src')]))
    for name, folder in {'TEMP': 'temp', 'TMP': 'temp', 'TMPDIR': 'temp', 'USERPROFILE': 'home',
                         'HOME': 'home', 'APPDATA': 'roaming', 'LOCALAPPDATA': 'local',
                         'NICEGUI_STORAGE_PATH': 'nicegui-storage'}.items():
        target = base / folder
        target.mkdir(exist_ok=True)
        env[name] = str(target)
    return env


def seed(base, offline=False):
    from PIL import Image, ImageDraw
    from pixivvault_nicegui.legacy.database import Database

    library = base / 'library'
    library.mkdir()
    db_path = library / 'fixture.sqlite'
    database = Database(db_path, sandbox_root=library)
    rows, authors, learning = [], [], []

    def image(path, number, page=0):
        frame = Image.new('RGB', (480, 360), color(number, page))
        draw = ImageDraw.Draw(frame)
        draw.rectangle((24, 24, 456, 336), outline=(245, 245, 245), width=8)
        draw.text((50, 60), f'{number:06d} / {page + 1}', fill=(255, 255, 255))
        frame.save(path)

    for index in range(AUTHORS):
        author_id = str(30000 + index)
        name = f'Bench Author {index:03d}'
        authors.append((author_id, name))
        folder = library / 'Images' / f'{name}({author_id})'
        folder.mkdir(parents=True)
        for offset in range(WORKS // AUTHORS):
            number = 100000 + index * (WORKS // AUTHORS) + offset
            title = f'Bench Work {number}'
            page_count = 1 + EXTRA_PAGES if number == 100000 else 1
            rows.append((str(number), title, page_count, '["bench"]', author_id, 'illust',
                         '2026-10-22', '2026-10-22', json.dumps({'urls': {
                             'small': f'https://synthetic.invalid/{number}-1.png'}})))
            for page in range(page_count):
                image(folder / f'{title}({number})_{page + 1}.png', number, page)
    with database.conn as db:
        db.executemany('INSERT INTO following_users(user_id,name) VALUES (?,?)', authors)
        db.executemany('INSERT INTO works(work_id,title,page_count,tags,user_id,content_type,'
                       'create_date,last_backup,work_meta) VALUES (?,?,?,?,?,?,?,?,?)', rows)
    database.set_setting('save_path', str(library / 'Images'))
    learning_root = base / 'learning'
    learning_root.mkdir()
    for number in range(800000, 800000 + LEARNING):
        learning.append(dict(work_id=str(number), title=f'Bench Learn {number}', author_id=str(90000 + number % 30),
                             author_name='Bench learning', tags=['bench'], source='ranking',
                             thumbnail_url=f'https://synthetic.invalid/{number}.png', x_restrict=0))
        image(learning_root / f'{number}.png', number)
    (base / 'learning.json').write_text(json.dumps(learning), encoding='utf-8')
    if offline:
        from tools.d6_offline import seed_caches
        from tools.d6_primary import seed_history
        seed_caches(database, rows, authors, learning)
        seed_history(database)
    database.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    database.conn.execute('PRAGMA journal_mode=DELETE')
    database.conn.close()
    return db_path


def serve_nice(base, offline=False, managed_fixture=False, personal_fixture=False):
    from tools.check_library_calendar_slider_owned import deny_external_connections
    network = deny_external_connections()
    from nicegui import app, ui
    from pixivvault_nicegui import learning_service, media, services
    from pixivvault_nicegui.bootstrap import register_pages
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.preferences import PreferencesStore
    reader = None
    if offline:
        from tools.d6_offline import install_recommendation_reader
        reader = install_recommendation_reader(base)
        from tools.d6_primary import install_nice_fixture
        install_nice_fixture(base, managed=managed_fixture)

    segments = {}
    if os.environ.get('PV_P6_SEGMENTS') == '1':
        from functools import wraps
        from pixivvault_nicegui.library_state import LibraryState
        from pixivvault_nicegui.ui.learning_view import LearningView
        from pixivvault_nicegui.ui.library_view import LibraryView
        from pixivvault_nicegui.ui.viewer_controller import ViewerController
        from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
        from pixivvault_nicegui.ui.viewer_backup_view import ViewerBackupView

        def instrument(owner, name):
            original = getattr(owner, name)
            @wraps(original)
            def timed(*args, **kwargs):
                start = time.perf_counter_ns()
                try:
                    return original(*args, **kwargs)
                finally:
                    segments.setdefault(f'{owner.__name__}.{name}', []).append(
                        (time.perf_counter_ns() - start) / 1_000_000)
            setattr(owner, name, timed)

        def instrument_async(owner, name):
            original = getattr(owner, name)

            @wraps(original)
            async def timed(*args, **kwargs):
                start = time.perf_counter_ns()
                try:
                    return await original(*args, **kwargs)
                finally:
                    segments.setdefault(f'{owner.__name__}.{name}', []).append(
                        (time.perf_counter_ns() - start) / 1_000_000)

            setattr(owner, name, timed)

        instrument_async(ViewerBackupView, 'refresh')
        instrument_async(services.ApplicationServices, 'recent_legacy_backup_authors')
        for owner, methods in ((LearningView, ('judge', '_start_save', 'refresh', 'request_image')),
                               (learning_service.LearningService, ('_record',)),
                               (LibraryView, ('reload', 'search', 'render_authors', '_make_author_card',
                                              '_build_viewer_state')),
                               (LibraryState, ('set_query',)),
                               (ViewerController, ('_on_key', 'move_page', 'update_viewer', 'request_image', '_image_loaded')),
                               (ArtworkViewer, ('set_metadata',))):
            for method in methods:
                instrument(owner, method)
        submit_record = learning_service.LearningService.submit_record
        @wraps(submit_record)
        def timed_submit(*args, **kwargs):
            start = time.perf_counter_ns()
            future = submit_record(*args, **kwargs)
            future.add_done_callback(lambda _: segments.setdefault('LearningService.queue_to_commit', []).append(
                (time.perf_counter_ns() - start) / 1_000_000))
            return future
        learning_service.LearningService.submit_record = timed_submit

    rows = json.loads((base / 'learning.json').read_text(encoding='utf-8'))
    artworks = tuple(
        Artwork(f"demo-{row['work_id']}", row['title'], row['author_name'], aspect_ratio=4 / 3,
                tags=tuple(row['tags']), author_id=row['author_id']) for row in rows)
    services.generate_demo_artworks = learning_service.generate_demo_artworks = lambda _count: artworks
    media._png = lambda work_id, _page, _variant, _ratio: (
        base / 'learning' / f"{work_id.removeprefix('demo-')}.png").read_bytes()
    paths = dict(learning_sandbox=base / 'learning-ledger',
                 library_readonly_db=base / 'library' / 'fixture.sqlite',
                 library_image_root=base / 'library' / 'Images', preferences_root=base / 'preferences',
                 legacy_copy_root=base / 'legacy-snapshots')
    if managed_fixture:
        from tools.ui_smoke_browser import FakeClient

        paths.pop('learning_sandbox')
        paths.update(pixiv_download_root=base / 'managed', live_client=FakeClient())
    if personal_fixture:
        paths['external_vault_root'] = base / 'vault'
    (base / 'legacy-snapshots').mkdir()
    (base / 'preferences').mkdir()
    prefs = PreferencesStore(base / 'preferences/preferences.sqlite3')
    try:
        prefs.set_setting('local_tagger_path', str(base / 'no-model'))
    finally:
        prefs.close()
    if managed_fixture:
        from tools.d6_primary import install_bookmark_fixture

        install_bookmark_fixture(base, paths['live_client'])
    register_pages(**paths)

    @app.get('/__p6_network')
    def network_counts():
        return (dict(network, fixture_reads=reader.reads, fixture_denials=reader.denials)
                if reader is not None else network)

    @app.get('/__p6_segments')
    def segment_counts():
        return segments

    ui.run(host='127.0.0.1', port=NICE_PORT, show=False, reload=False, native=False,
           binding_refresh_interval=None)


@contextmanager
def server(base, name, command, cwd, env, port):
    url = f'http://127.0.0.1:{port}/'
    with (base / f'{name}.log').open('wb') as log, socket.socket() as probe:
        probe.bind(('127.0.0.1', port))
    started = time.perf_counter_ns()
    with (base / f'{name}.log').open('ab') as log, subprocess.Popen(
        command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW
    ) as process:
        (base / f'{name}-owned.json').write_text(json.dumps({'pid': process.pid, 'port': port}), encoding='utf-8')
        try:
            deadline = time.monotonic() + 35
            while True:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f'{name} did not start (exit={process.poll()})')
                try:
                    with urllib.request.urlopen(url, timeout=2) as response:
                        if response.status == 200:
                            (base / f'{name}-server-startup.json').write_text(
                                json.dumps({'process_to_http_ms': (time.perf_counter_ns() - started) / 1_000_000}),
                                encoding='utf-8')
                            break
                except OSError:
                    time.sleep(0.15)
            yield url
        finally:
            if process.poll() is None:
                process.terminate()  # only the Popen child owned by this run
                process.wait(timeout=10)


def browser_run(base, url, name, env, probe_only, repetitions, cases, offline=False, owned=None):
    from playwright.sync_api import sync_playwright
    # The bundled Chromium avoids machine Edge profile/import policies.
    os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(Path(os.environ['LOCALAPPDATA']) / 'ms-playwright'))
    os.environ.update({name: env[name] for name in ('TEMP', 'TMP', 'TMPDIR')})
    with sync_playwright() as playwright:
        args = ['--proxy-server=http://127.0.0.1:1', '--disable-background-networking',
                '--disable-component-update', '--no-first-run']
        if offline:
            args += ['--disable-gpu', '--disable-gpu-compositing', '--use-angle=swiftshader']
        if owned is not None:
            owned.observe()
        context = playwright.chromium.launch_persistent_context(
            str(base / f'{name}-browser'), headless=True, env=env, timeout=25000,
            args=args,
            service_workers='block', viewport={'width': 1280, 'height': 800})
        out_of_origin = []
        def route(request):
            if request.request.url.startswith(url):
                request.continue_()
            else:
                out_of_origin.append(1)
                request.abort()
        context.route('**/*', route)
        try:
            page = context.pages[0]
            if name == 'nice' and os.environ.get('PV_P6_SEGMENTS') == '1':
                page.add_init_script('''(() => {
                  const decode = HTMLImageElement.prototype.decode;
                  window.__p6decodes = [];
                  HTMLImageElement.prototype.decode = function() {
                    const start = performance.now();
                    return decode.call(this).then(value => {
                      window.__p6decodes.push(performance.now() - start); return value;
                    }, error => { throw error; });
                  };
                })()''')
            page.goto(url, timeout=25000)
            if name == 'original':
                page.locator('flt-semantics-placeholder').evaluate('(e) => e.click()', timeout=30000)
            elif offline:
                page.wait_for_function('window.did_handshake === true', timeout=15000)
            if owned is not None:
                owned.observe()
            if probe_only:
                return probe(page, base, name)
            return measure(page, base, name, repetitions, cases, offline=offline)
        finally:
            if owned is not None:
                owned.observe()
            context.close()
            (base / f'{name}-browser-network.json').write_text(
                json.dumps({'nonlocal_requests_blocked': len(out_of_origin)}), encoding='utf-8')
            if name == 'nice':
                with urllib.request.urlopen(url + '__p6_network', timeout=5) as response:
                    (base / 'nice-server-network.json').write_bytes(response.read())
                if os.environ.get('PV_P6_SEGMENTS') == '1':
                    with urllib.request.urlopen(url + '__p6_segments', timeout=5) as response:
                        (base / 'nice-server-segments.json').write_bytes(response.read())


def probe(page, base, name):
    tab = (lambda label: page.locator('flt-semantics[role=button]').filter(has_text=label).first
           if name == 'original' else page.get_by_test_id(label))
    for section, flet in (('learning', '学習'), ('library', 'ライブラリ')):
        tab(flet if name == 'original' else f'tab-{section}').click()
        page.wait_for_timeout(2200)
        page.screenshot(path=base / f'{name}-{section}.png', timeout=15000)
        (base / f'{name}-{section}.txt').write_text(
            page.locator('flt-semantics').evaluate_all('els => els.map(e=>[e.id,e.getAttribute("role"),'
                'e.getAttribute("aria-label"),e.textContent].join(" | ")).join("\\n")')
            if name == 'original' else page.locator('body').inner_text(), encoding='utf-8')


def measure(page, base, name, repetitions, cases, offline=False):
    from PIL import Image

    original = name == 'original'
    records = {}
    segments = {}
    milestones = {}
    dom_segments = {}
    samples = base / f'{name}-samples.json'
    page.set_default_timeout(9000)

    def click(locator):
        box = locator.bounding_box()
        if box is None:
            raise RuntimeError('expected control is absent')
        page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)

    def tab(section):
        if original:
            label = {'learning': '学習', 'library': 'ライブラリ'}[section]
            return page.get_by_role('button', name=label, exact=True).first
        return page.get_by_test_id(f'tab-{section}')

    def paint(active_page=page):
        active_page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')

    def elapsed(operation, action, ready, *, active_page=page):
        tracing = not original and os.environ.get('PV_P6_SEGMENTS') == '1' and operation in (
            'learning', 'library_search', 'viewer_next')
        if tracing:
            page.evaluate('''op => {
              const select = () => {
                if (op === 'learning') return [...document.querySelectorAll('.pv-learning-work-title')]
                  .map(e => e.textContent.trim()).find(t => /^Bench Learn [0-9]{6}$/.test(t)) || '';
                if (op === 'viewer_next') return document.querySelector('[data-testid=library-viewer] .pv-counter')?.textContent || '';
                const input = document.querySelector('input[placeholder="タイトル・作者・タグを検索"]');
                const card = [...document.querySelectorAll('.pv-library-author-card .pv-library-card-title')]
                  .find(e => e.textContent.trim() === input?.value);
                return card ? input.value : '';
              };
              const before = select();
              const state = {start: null, changed: null};
              const onEvent = e => {
                if ((op === 'learning' && e.type === 'keydown' && e.key === '3') ||
                    (op === 'viewer_next' && e.type === 'keydown' && e.key === 'ArrowRight') ||
                    (op === 'library_search' && e.type === 'input' &&
                     e.target.matches('input[data-testid=library-search], [data-testid=library-search] input'))) state.start = performance.now();
              };
              document.addEventListener('keydown', onEvent, true);
              document.addEventListener('input', onEvent, true);
              const observer = new MutationObserver(() => {
                if (state.start !== null && state.changed === null && select() && select() !== before)
                  state.changed = performance.now();
              });
              observer.observe(document.body, {subtree: true, childList: true, attributes: true, characterData: true});
              window.__p6Trace = {state, stop() {
                observer.disconnect(); document.removeEventListener('keydown', onEvent, true);
                document.removeEventListener('input', onEvent, true);
                return state.start !== null && state.changed !== null ? state.changed - state.start : null;
              }};
            }''', operation)
        started = time.perf_counter_ns()
        action()
        action_done = time.perf_counter_ns()
        ready()
        ready_done = time.perf_counter_ns()
        paint(active_page)
        finished = time.perf_counter_ns()
        records.setdefault(operation, []).append((finished - started) / 1_000_000)
        segments.setdefault(operation, []).append({'action_ms': (action_done-started)/1_000_000,
            'ready_ms': (ready_done-action_done)/1_000_000, 'paint_ms': (finished-ready_done)/1_000_000})
        if tracing:
            dom_segments.setdefault(operation, []).append(page.evaluate('() => window.__p6Trace.stop()'))
        samples.write_text(json.dumps(records, indent=2), encoding='utf-8')

    def image_ready(number, page_no=0):
        expected = color(number, page_no)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            payload = page.screenshot(timeout=5000, animations='disabled')
            with Image.open(io.BytesIO(payload)) as frame:
                # Large, unique colors embedded in the same fixture PNG in both apps.
                frame = frame.crop((0, 250, frame.width, frame.height)).resize((160, 68), Image.Resampling.NEAREST)
                if any(count >= 90 and pixel == expected for count, pixel in
                       frame.convert('RGB').getcolors(frame.width * frame.height)):
                    return
        (base / f'{name}-image-timeout.png').write_bytes(payload)
        raise RuntimeError(f'{name}: expected painted fixture {number}, page {page_no + 1}')

    def author(number):
        label = f'Bench Author {number:03d}'
        if original:
            return page.locator(f'flt-semantics[aria-label^="{label}"]')
        title = page.locator('.pv-library-card-title').filter(has_text=re.compile(f'^{label}$'))
        return page.get_by_test_id('library-authors-scroll').locator('.pv-library-author-card').filter(
            has=title).get_by_test_id('library-author-open')

    def ready_library():
        author(0).first.wait_for(state='visible', timeout=30000)
        page.get_by_text('200 人の作者中 50 人を表示 / 全 200 人' if original else
                         '50 / 200 作者表示（全200作者）', exact=True).first.wait_for(timeout=30000)

    def first_author():
        return page.evaluate('''({original}) => {
          const selector = original ? 'flt-semantics[aria-label^="Bench Author "]' : '[data-testid=library-author-open]';
          return [...document.querySelectorAll(selector)].map(e => {
            const r = e.getBoundingClientRect();
            return r.bottom > (original ? 398 : 302) && r.top < 760 && r.height ?
              ((e.getAttribute('aria-label') || '').match(/Bench Author [0-9]{3}/) || [])[0] : null;
          }).find(Boolean) || '';
        }''', {'original': original})

    def scroll_changed(previous, down):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = first_author()
            if current and (current > previous if down else current < previous):
                return
            paint()
        raise RuntimeError(f'{name}: wheel did not change the first visible author ({previous})')

    def learning():
        tab('learning').click()
        stage = page if original else page.locator('.pv-learning')
        picture = stage.get_by_text('Bench Learn 800000', exact=True).first
        picture.wait_for()
        image_ready(800000)
        title_selector = ('flt-semantics' if original else '.pv-learning-work-title')
        seen = {'Bench Learn 800000'}
        for _ in range(repetitions):
            def next_card():
                start = time.perf_counter_ns()
                handle = page.wait_for_function('''({seen, selector}) => [...document.querySelectorAll(selector)]
                    .map(e => e.textContent.trim()).find(t => /^Bench Learn [0-9]{6}$/.test(t) && !seen.includes(t))''',
                    arg={'seen': sorted(seen), 'selector': title_selector}, timeout=9000)
                title = handle.json_value()
                number = int(title.rsplit(' ', 1)[-1])
                title_time = time.perf_counter_ns()
                image_ready(number)
                image_time = time.perf_counter_ns()
                milestones.setdefault('learning', []).append({'title_ms': (title_time-start)/1_000_000,
                    'image_check_ms': (image_time-title_time)/1_000_000})
                seen.add(title)
            elapsed('learning', lambda: page.keyboard.press('3'), next_card)

    def library_display():
        tab('library').click()
        ready_library()
        # Warm tab revisit. Leaving via the learning tab uses the normal shell handler.
        for _ in range(repetitions):
            tab('learning').click()
            author(0).first.wait_for(state='hidden')
            elapsed('library_display', lambda: tab('library').click(), ready_library)

    def library_scroll():
        tab('library').click()
        ready_library()
        page.mouse.move(700, 620)
        for index in range(repetitions):
            previous = first_author()
            down = index % 2 == 0
            elapsed('library_scroll', lambda: page.mouse.wheel(0, 630 if down else -630),
                    lambda: scroll_changed(previous, down))
            # Allow wheel animation to settle before changing directions.
            page.wait_for_timeout(350)

    def field():
        if original:
            # CanvasKit creates a native edit field only after focusing the Flutter field.
            page.mouse.click(330, 332)
            return page.locator('flt-semantics input:visible, flt-text-editing-host input:visible').first
        return page.locator('input[data-testid=library-search]:visible, [data-testid=library-search] input:visible').first

    def library_search():
        tab('library').click()
        ready_library()
        if not original and not field().is_visible():
            page.get_by_test_id('toolbar-toggle-library').click()
        for index in range(repetitions):
            number = 150 + index
            label = f'Bench Author {number:03d}'
            search = field()
            search.wait_for()
            elapsed('library_search', lambda: search.fill(label), lambda: author(number).first.wait_for())

    def viewer():
        # Start from the unfiltered author grid even after the search samples.
        page.reload(wait_until='load')
        if original:
            page.locator('flt-semantics-placeholder').evaluate('(e) => e.click()', timeout=30000)
        elif offline:
            page.wait_for_function('window.did_handshake === true', timeout=15000)
        tab('library').click()
        if original and 'library_search' in cases:
            field().fill('')
        ready_library()
        wanted = author(0).first
        wanted.wait_for()
        if original:
            click(wanted.locator('flt-semantics[role=button]').first)
            card = page.locator('flt-semantics[role=button]').filter(
                has_text='クリックで p.1 から画集ビューアを開きます').first
        else:
            wanted.click()
            card = page.locator('[data-work-id="100000"][data-page-no="0"]').first

        first_counter = page.get_by_text(f'1 / {EXTRA_PAGES + 1}' if original else
                                         f'1/{EXTRA_PAGES + 1}', exact=True).filter(visible=True).first

        def ready_first():
            first_counter.wait_for()
            image_ready(100000)

        need_navigation = bool({'viewer_next', 'viewer_burst'}.intersection(cases))
        if 'viewer_open' in cases:
            for index in range(repetitions):
                elapsed('viewer_open', card.click, ready_first)
                if need_navigation and index == repetitions - 1:
                    break
                page.keyboard.press('Escape')
                first_counter.wait_for(state='hidden')
                card.click(trial=True)
        if not need_navigation:
            return
        if 'viewer_open' not in cases:
            card.click()
            ready_first()
        def armed():
            if not original:
                # Pixel paint precedes the verified-image load event's return
                # to the server; the viewer deliberately rejects keys until it
                # has acknowledged that event. Wait outside the sample.
                page.wait_for_function('''() => document.querySelector(
                    '[data-testid="library-viewer-image"]')?.getAttribute('aria-busy') === 'false' ''')
        for index in range(1, repetitions + 1 if 'viewer_next' in cases else 1):
            armed()
            expected = f'{index + 1} / {EXTRA_PAGES + 1}' if original else f'{index + 1}/{EXTRA_PAGES + 1}'
            def next_page():
                start = time.perf_counter_ns()
                page.get_by_text(expected, exact=True).first.wait_for()
                title_time = time.perf_counter_ns()
                image_ready(100000, index)
                image_time = time.perf_counter_ns()
                milestones.setdefault('viewer_next', []).append({'page_label_ms': (title_time-start)/1_000_000,
                    'image_check_ms': (image_time-title_time)/1_000_000})
            elapsed('viewer_next', lambda: page.keyboard.press('ArrowRight'), next_page)
        if 'viewer_burst' in cases:
            from tools.d6_primary import measure_viewer_burst

            def reopen_first():
                # Start every burst from a verified first page. A missed key
                # in the previous sample must not prevent the next setup.
                page.keyboard.press('Escape')
                page.get_by_text(re.compile(r'^\d+\s*/\s*25$')).filter(visible=True).first.wait_for(state='hidden')
                card.click()
                ready_first()

            try:
                measure_viewer_burst(page, base, original, repetitions, elapsed, image_ready, armed,
                                     reopen_first)
            except Exception as exc:
                failures['viewer_burst'] = f'{type(exc).__name__}: {exc}'

    failures = {}
    if offline:
        from tools.d6_offline import measure_first_open
        from tools.d6_primary import measure_primary
        failures.update(measure_primary(page, base, original, repetitions, cases, elapsed))
        failures.update(measure_first_open(page, base, original, repetitions, cases, elapsed, color) or {})
    runs = list(zip(CASES, (learning, library_display, library_scroll, library_search, viewer)))
    for case, run in runs:
        if case in cases or (case == 'viewer_next' and {'viewer_open', 'viewer_burst'}.intersection(cases)):
            try:
                run()
            except Exception as exc:
                failures[case] = type(exc).__name__
                page.screenshot(path=base / f'{name}-{case}-failed.png', timeout=5000)
                if original:
                    selectors = 'els => els.map(e=>[e.getAttribute("role"),e.getAttribute("aria-label"),e.textContent.slice(0,90)])'
                    diagnostics = page.locator('flt-semantics').evaluate_all(selectors)
                else:
                    diagnostics = page.locator('body').inner_text()
                (base / f'{name}-{case}-failed.json').write_text(
                    json.dumps({'error': str(exc), 'browser': diagnostics}, ensure_ascii=False), encoding='utf-8')
    summary = {key: {'n': len(values), 'median_ms': statistics.median(values),
                     'p95_ms': sorted(values)[math.ceil(len(values) * .95) - 1]}
               for key, values in records.items()}
    (base / f'{name}-summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    (base / f'{name}-segments.json').write_text(json.dumps(segments, indent=2), encoding='utf-8')
    (base / f'{name}-milestones.json').write_text(json.dumps(milestones, indent=2), encoding='utf-8')
    if not original:
        timings = page.evaluate('''() => performance.getEntriesByType('resource')
          .filter(e => e.name.includes('/media/')).map(e => ({duration: e.duration,
          response: e.responseEnd-e.responseStart, transfer: e.transferSize}))''')
        (base / 'nice-media-timing.json').write_text(json.dumps(timings, indent=2), encoding='utf-8')
        if os.environ.get('PV_P6_SEGMENTS') == '1':
            (base / 'nice-dom-segments.json').write_text(json.dumps(dom_segments, indent=2), encoding='utf-8')
            (base / 'nice-decode-segments.json').write_text(
                json.dumps(page.evaluate('() => window.__p6decodes || []'), indent=2), encoding='utf-8')
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--serve-nice', action='store_true')
    parser.add_argument('--managed-fixture', action='store_true')
    parser.add_argument('--personal-fixture', action='store_true')
    parser.add_argument('--probe', action='store_true')
    parser.add_argument('--only', choices=('original', 'nice'))
    parser.add_argument('--repetitions', type=int, default=20)
    parser.add_argument('--offline-cache', action='store_true')
    parser.add_argument('--nice-first', action='store_true')
    parser.add_argument('--case', choices=tuple(dict.fromkeys(CASES + OFFLINE_CASES + PRIMARY_CASES)), action='append')
    args = parser.parse_args()
    base = args.out.resolve()
    if base.drive.upper() != 'S:':
        parser.error('output must stay on S:')
    minimum = 1 if args.offline_cache else 20
    if not minimum <= args.repetitions <= EXTRA_PAGES:
        parser.error(f'repetitions must be {minimum}–{EXTRA_PAGES}')
    if args.serve_nice:
        serve_nice(base, args.offline_cache, args.managed_fixture, args.personal_fixture)
        return
    if args.offline_cache and Path('S:/Work/_tmp/PV/sup/D6_QUIET.flag').exists():
        parser.error('shared quiet flag is active')
    if not args.offline_cache and set(args.case or ()).difference(CASES):
        parser.error('the selected case requires --offline-cache')
    base.mkdir(parents=True)
    cases, failures = args.case or (OFFLINE_CASES if args.offline_cache else CASES), {}
    env = isolated_environment(base)
    owned = None
    if args.offline_cache:
        from tools.d6_offline import verify_copies
        from tools.ui_tone_evidence import OwnedProcesses
        owned = OwnedProcesses()
    db_path = seed(base, args.offline_cache)
    original = base / 'original'
    original.mkdir()
    revision = original_copy(original) if args.only != 'nice' else None
    with sqlite3.connect(db_path) as db:
        sizes = {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                 for table in ('works', 'following_users', 'discovery_swipe_history')}
    (base / 'fixture.json').write_text(json.dumps({'original_revision': revision,
        'nice_revision': git(ROOT, 'rev-parse', 'HEAD').decode().strip(), 'db_rows_initial': sizes,
        'order': ['nice', 'original'] if args.nice_first else ['original', 'nice'],
        'library_images': WORKS + EXTRA_PAGES, 'learning_candidates': LEARNING, 'learning_images': LEARNING},
        indent=2), encoding='utf-8')
    if args.only != 'nice':
        shutil.copyfile(db_path, original / 'fixture.sqlite')
        shutil.copyfile(base / 'learning.json', original / 'learning.json')
        shutil.copytree(base / 'learning', original / 'learning')
    if args.offline_cache:
        copies = [db_path] if args.only == 'nice' else [db_path, original / 'fixture.sqlite']
        fixture = verify_copies(base, copies, [base / 'library' / 'Images'])
        (base / 'offline-fixture.json').write_text(json.dumps(fixture, indent=2), encoding='utf-8')
    def run_original():
        flet_env = dict(env, PIXIVVAULT_DB_PATH=str(original / 'fixture.sqlite'), PV_WEB_PORT=str(ORIGINAL_PORT),
                        PV_LOCK_PORT=str(ORIGINAL_PORT + 1), PV_SERVER_PORT=str(ORIGINAL_PORT + 2),
                        PV_NO_BROWSER_COOKIES='1', PV_NO_TRAY='1', FLET_SERVER_IP='127.0.0.1',
                        PV_P6_OFFLINE='1' if args.offline_cache else '0')
        with server(base, 'original', [str(ORIGINAL_PYTHON), '-B', str(ROOT / 'tools/original_run/p6_original.py')],
                    original, flet_env, ORIGINAL_PORT) as url:
            failures['original'] = browser_run(base, url, 'original', env, args.probe, args.repetitions, cases,
                                               args.offline_cache, owned)
    def run_nice():
        command = [sys.executable, '-B', __file__, '--out', str(base), '--serve-nice']
        if args.offline_cache:
            command.append('--offline-cache')
        if args.managed_fixture:
            command.append('--managed-fixture')
        if 'tab_personal' in cases:
            command.append('--personal-fixture')
        with server(base, 'nice', command,
                    ROOT, env, NICE_PORT) as url:
            failures['nice'] = browser_run(base, url, 'nice', env, args.probe, args.repetitions, cases,
                                           args.offline_cache, owned)
    order = [('original', run_original), ('nice', run_nice)]
    if args.nice_first:
        order.reverse()
    try:
        for name, run in order:
            if args.only is not None and args.only != name:
                continue
            try:
                run()
            except Exception as exc:
                failures[name] = {'runner': f'{type(exc).__name__}: {exc}'}
    finally:
        if owned is not None:
            result = owned.result(base, [ORIGINAL_PORT, ORIGINAL_PORT + 1, ORIGINAL_PORT + 2, NICE_PORT])
            (base / 'cleanup-processes.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
        (base / 'browser-result.json').write_text(json.dumps(failures, indent=2), encoding='utf-8')
    return any(failures.values())


if __name__ == '__main__':
    raise SystemExit(main())
