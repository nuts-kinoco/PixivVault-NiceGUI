"""Synthetic inputs and browser operations for the D6 comparison on both apps."""

import json
import re
import sqlite3
import time
from datetime import datetime

from tools.d6_offline import thumbnail


HISTORY_IDS = tuple(str(number) for number in range(100000, 100020))
SCREENS = {
    'settings': ('settings', 'フォロー中リストの同期', 'preference-download_interval'),
    'view_history': ('view-history', '閲覧履歴 20件（学習タブ）', 'view-history-status'),
    'tab_download': ('download', 'フォロー中の作者', 'unified-mode-followed'),
    'tab_queue': ('queue', '現在のジョブ', 'queue-list'),
    'tab_failed': ('failed', 'ダウンロード失敗キュー・保存品質異常リスト', 'failed-count'),
    'tab_dedup': ('dedup', '重複候補の確認', 'duplicate-scan'),
    'tab_learning': ('learning', 'Bench Learn 800000', None),
    'tab_library': ('library', 'Bench Author 000', 'library-author-open'),
    'ranking': ('ranking', 'Bench Work 100000', None),
    'tab_personal': ('personal', '自分のランキング', 'personal-ranking-view'),
    'backup_history': ('history', 'Bench Author 199', None),
}


def seed_history(database):
    for work_id in HISTORY_IDS:
        database.record_discovery_open(work_id, title=f'Bench Work {work_id}',
                                       author_name=f'Bench Author {(int(work_id) - 100000) // 10:03d}')


class RankingFixture:
    """Rank the first twenty saved works and serve their existing PNG bytes."""

    def __init__(self, library):
        with sqlite3.connect(library / 'fixture.sqlite') as db:
            rows = db.execute('SELECT work_id, title, page_count, user_id, name FROM works '
                              'JOIN following_users USING(user_id) ORDER BY work_id LIMIT 20').fetchall()
        self.paths = {}
        self.rows = []
        for index, (work_id, title, pages, user_id, author) in enumerate(rows, 1):
            url = thumbnail(f'{work_id}-1.png')
            self.paths[url] = library / 'Images' / f'{author}({user_id})' / f'{title}({work_id})_1.png'
            self.rows.append(dict(illust_id=int(work_id), user_id=int(user_id), title=title, user_name=author,
                                  rank=index, yes_rank=index, illust_type=0, illust_page_count=pages,
                                  tags=['bench'], rating_count=20, view_count=40, ai_type=1, url=url))

    def get_ranking(self, mode, content, page, date=None, lane=None):
        return list(self.rows) if page == 1 and content == 'illust' else []

    def get_image_bytes(self, url):
        return self.paths[url].read_bytes()

    def require_identity(self):
        return '39999'


def install_bookmark_fixture(base, fake):
    from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark

    fixture = RankingFixture(base / 'library')
    records = tuple(RemoteBookmark(str(row['illust_id']), 'illustration', 'show', row['title'],
                                   str(row['user_id']), row['user_name'], ('bench',), row['url'],
                                   '2026-10-23' if row['illust_id'] == 100000 else '2026-10-22',
                                   row['illust_page_count'], 0, 0) for row in fixture.rows)
    fake._verified_identity = fixture.require_identity()
    learning_images = {thumbnail(path.name): path for path in (base / 'learning').glob('*.png')}
    def read_image(url):
        if url in learning_images:
            return learning_images[url].read_bytes()
        return fixture.get_image_bytes(url)
    fake.get_image_bytes = read_image
    store = BookmarkCacheStore(base / 'preferences')
    try:
        store.write(fake._verified_identity, datetime.now().isoformat(), records,
                    expected_revision=store.revision())
    finally:
        store.close()


def install_nice_fixture(base, *, managed):
    from pixivvault_nicegui.ranking_source import RankingSource
    from pixivvault_nicegui.remote_media import RemoteBookmarkImages
    from pixivvault_nicegui.services import ApplicationServices

    fixture = RankingFixture(base / 'library')
    initialize = ApplicationServices.__init__

    def with_fixture(services, *args, **kwargs):
        initialize(services, *args, **kwargs)
        services.ranking_source = RankingSource(fixture)
        services.acquire_ranking_images = lambda rows: services.images.acquire_catalog(
            RemoteBookmarkImages(fixture, tuple(rows)))
        if managed:
            from pixivvault_nicegui.learning_service import LearningService

            services.learning = LearningService(base / 'learning-ledger', services.artworks)
        learning = services.learning
        if learning is not None:
            def install_history():
                db = learning._database()
                if not db.get_discovery_view_history():
                    seed_history(db)
            learning._submit(install_history).result(timeout=10)

    ApplicationServices.__init__ = with_fixture


def measure_primary(page, base, original, repetitions, cases, elapsed):
    from tools.original_run import capture_original as flet

    selected = [operation for operation in SCREENS if operation in cases]
    if not selected and 'startup' not in cases:
        return {}
    failures = {}
    url = page.url
    name = 'original' if original else 'nice'

    def record_failure(operation, trial, exc):
        message, _, _ = str(exc).partition('\n')
        failures[operation] = f'{type(exc).__name__}: {message}'
        dump = trial.evaluate(flet.OUTLINE_JS) if original else trial.locator('body').inner_text()
        (base / f'{name}-{operation}-failed.json').write_text(
            json.dumps({'error': str(exc), 'screen': dump}, ensure_ascii=False), encoding='utf-8')

    def go(trial, screen):
        if original:
            if screen == 'view-history':
                rows = trial.evaluate(flet.OUTLINE_JS)
                label = next((row['text'] for row in rows if row['text'].startswith('閲覧履歴（学習タブ')), None)
                if label is None:
                    raise RuntimeError('Flet view history opener is not visible')
                flet.click_header(trial, label)
            elif screen == 'personal':
                flet.click_label(trial, '自分')
            else:
                flet.open_screen(trial, screen)
        else:
            opener = {'settings': 'preferences-open', 'view-history': 'view-history-open'}.get(screen,
                                                                                              f'tab-{screen}')
            trial.get_by_test_id(opener).click()

    def ready(trial, operation):
        _, caption, port_id = SCREENS[operation]
        if operation in {'tab_dedup', 'tab_personal', 'settings'}:
            # Observe the next actual visible frame on both applications. Long
            # locator polling backoffs can dominate these short screen switches.
            if operation == 'tab_dedup':
                caption = 'スキャンして更新'
            selector = 'flt-semantics' if original else f'[data-testid="{port_id}"]'
            trial.wait_for_function('''([selector, caption]) => {
                const matches = node => node.textContent.trim() === caption ||
                    node.getAttribute('aria-label') === caption;
                return [...document.querySelectorAll(selector)].some(node =>
                    (!caption || matches(node)) && node.getBoundingClientRect().height > 0 &&
                    node.checkVisibility({visibilityProperty: true}));
            }''', arg=[selector, caption if original else None], timeout=6000)
            return
        if not original and operation == 'tab_library':
            trial.get_by_test_id('library-author-open').and_(
                trial.get_by_role('button', name='Bench Author 000', exact=True)
            ).first.click(trial=True)
            return
        if original and operation == 'tab_library':
            # The same author name also appears on the preceding download tab.
            # Require the actual library card's action, not a matching label.
            trial.locator('flt-semantics[aria-label^="Bench Author 000"] '
                          'flt-semantics[role=button]').filter(
                              has_text='この作者の作品一覧を開きます').first.wait_for(state='visible')
            return
        if original:
            if operation in {'backup_history', 'ranking'}:
                locator = trial.locator(f'flt-semantics[aria-label*="{caption}"]')
                locator = locator.or_(trial.locator('flt-semantics').get_by_text(caption, exact=False).last)
            else:
                locator = trial.get_by_text(caption, exact=False)
        elif port_id:
            locator = trial.get_by_test_id(port_id)
            if operation == 'view_history':
                locator = locator.filter(has_text=re.compile(r'^20件$'))
        else:
            locator = trial.get_by_text(caption, exact=True)
        locator.filter(visible=True).first.wait_for()

    def start(trial):
        trial.goto(url, wait_until='domcontentloaded', timeout=25000)
        if original:
            flet.enable_semantics(trial)
        else:
            trial.wait_for_function('window.did_handshake === true', timeout=15000)

    for _ in range(repetitions):
        trial = page.context.new_page()
        trial.set_default_timeout(6000)
        try:
            try:
                if 'startup' in cases and 'startup' not in failures:
                    elapsed('startup', lambda: start(trial), lambda: ready(trial, 'tab_download'), active_page=trial)
                else:
                    start(trial)
            except Exception as exc:
                record_failure('startup', trial, exc)
                break
            # Download is the default screen. Measure its revisit from the normal queue tab.
            for operation in selected:
                if operation in failures:
                    continue
                screen = SCREENS[operation][0]
                try:
                    if operation in {'tab_download', 'tab_queue'}:
                        previous = 'tab_queue' if operation == 'tab_download' else 'tab_download'
                        go(trial, SCREENS[previous][0])
                        ready(trial, previous)
                    if original and operation == 'tab_personal' and 'ranking' not in selected:
                        go(trial, 'ranking')
                    if original and operation == 'view_history':
                        # The settings dialog may disappear a frame before the
                        # header's accessibility nodes are restored by Flutter.
                        trial.wait_for_function(f"""() => ({flet.OUTLINE_JS})().some(row =>
                            row.text.startsWith('閲覧履歴（学習タブ') && row.rect[2] > 0 && row.rect[2] <= 48)""")
                    if not original and operation in {'settings', 'view_history'}:
                        # The asynchronously loaded history count changes the
                        # header geometry. Settle the fixture before timing a
                        # physical click and verify which button received it.
                        trial.wait_for_function("""() => {
                            const badge = document.querySelector('[data-testid=view-history-open] .q-badge');
                            return badge && badge.textContent.trim() === '20' &&
                                badge.checkVisibility({visibilityProperty:true});
                        }""")
                        expected = 'preferences-open' if operation == 'settings' else 'view-history-open'
                        trial.evaluate("""expected => {
                            window.__p6HeaderTarget = null;
                            document.addEventListener('click', event => {
                                window.__p6HeaderTarget = event.target.closest('[data-testid]')?.dataset.testid || '';
                            }, {capture:true, once:true});
                        }""", expected)
                    def action():
                        go(trial, screen)
                        if not original and operation in {'settings', 'view_history'}:
                            actual = trial.evaluate('window.__p6HeaderTarget')
                            if actual != expected:
                                raise RuntimeError(f'header click reached {actual}, expected {expected}')
                    elapsed(operation, action, lambda: ready(trial, operation), active_page=trial)
                    if operation in {'view_history', 'settings'}:
                        if original:
                            dialog = trial.locator('flt-semantics[role=alertdialog]').filter(visible=True).first
                            dialog.get_by_text('閉じる', exact=True).last.click()
                            dialog.wait_for(state='hidden')
                        else:
                            trial.get_by_test_id('view-history-close' if operation == 'view_history'
                                                 else 'preferences-close-top').click()
                            dialog_id = 'view-history-dialog' if operation == 'view_history' else 'preferences-dialog'
                            trial.get_by_test_id(dialog_id).wait_for(state='hidden')
                except Exception as exc:
                    record_failure(operation, trial, exc)
                    if not original and operation in {'settings', 'view_history'}:
                        break
        finally:
            trial.close()
    page.bring_to_front()
    return failures


def measure_viewer_burst(page, base, original, repetitions, elapsed, image_ready, armed, reopen_first):
    """Count how many of three rapid physical arrow presses reach the screen."""
    name = 'original' if original else 'nice'
    counter = page.get_by_text(re.compile(r'^\d+\s*/\s*25$')).filter(visible=True).first
    results = []
    key_times = []
    try:
        for _ in range(repetitions):
            reopen_first()
            armed()

            def send_keys():
                start = time.monotonic()
                times = []
                for index in range(3):
                    remaining = start + index * .12 - time.monotonic()
                    if remaining > 0:
                        time.sleep(remaining)
                    times.append((time.monotonic() - start) * 1000)
                    page.keyboard.press('ArrowRight')
                key_times.append(times)

            def rendered():
                page.wait_for_timeout(300)
                number = int(counter.inner_text().split('/')[0])
                image_ready(100000, number - 1)
                results.append(number)

            elapsed('viewer_burst', send_keys, rendered)
    finally:
        (base / f'{name}-viewer-burst.json').write_text(json.dumps({'target_page': 4, 'actual_pages': results,
            'key_send_ms': key_times}), encoding='utf-8')
