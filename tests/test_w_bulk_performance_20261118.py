import gc
import time
from html.parser import HTMLParser

import pytest

from test_w_dl_screen_20261118 import ACCOUNT, author_rows, finish, make
from pixivvault_nicegui import unified_download_state as U
from pixivvault_nicegui.batch_runs import RunHandle


@pytest.fixture
def collect_prior_view_objects():
    # Collect unreachable objects from earlier tests before creating the timed view.
    gc.collect()


@pytest.mark.asyncio
@pytest.mark.usefixtures('collect_prior_view_objects')
@pytest.mark.parametrize('count', [5000, 20000])
async def test_select_many_targets_has_bounded_rendering(tmp_path, count):
    services, client, view = make(tmp_path, author_rows(count))
    try:
        await view.reload()
        started = time.perf_counter()
        view.select_all_shown()
        elapsed = time.perf_counter() - started
        for page in range(1, 9):
            view.go_page(1)
            view.select_all_shown()
        print(f'count={count} select={elapsed:.3f}s chips={len(view._chips)}')
        assert [row['user_id'] for row in view.targets] == [row['user_id'] for row in view.shown_authors()[:450]]
        assert len(view.targets) == 450
        assert len(view._chips) == 400
        assert any(getattr(element, 'text', None) == '\u307b\u304b 50 \u4eba' for element in client.elements.values())
        assert elapsed < 1.0
    finally:
        finish(services, client)


@pytest.mark.asyncio
async def test_many_targets_keep_chip_element_count_bounded(tmp_path):
    services, client, view = make(tmp_path, author_rows(5000))
    try:
        await view.reload()
        before = len(client.elements)
        for page in range(9):
            if page:
                view.go_page(1)
            view.select_all_shown()
        assert len(view.targets) == 450
        assert len(view._chips) == 400
        assert any(getattr(element, 'text', None) == '\u307b\u304b 50 \u4eba' for element in client.elements.values())
        # Static author text does not need thousands of individually reactive elements.
        assert len(client.elements) - before <= 1700
    finally:
        finish(services, client)


def test_bulk_run_registers_ordered_pending_authors_with_one_insert(tmp_path):
    from pixivvault_nicegui.batch_runs import BatchRunLedger

    ledger = BatchRunLedger(tmp_path / 'runs')
    author_ids = tuple(str(index) for index in range(1001, 6001))
    inserts = []
    try:
        ledger._connection.set_trace_callback(
            lambda sql: inserts.append(True) if sql.startswith('INSERT INTO run_authors') else None)
        handle = ledger.begin_run('authors', 'manual', 'both', (*author_ids, author_ids[0]),
                                  account_id=ACCOUNT)
        rows = ledger.authors(handle.run_id)
        assert tuple((row.seq, row.author_id, row.state) for row in rows) == tuple(
            (index, author, 'pending') for index, author in enumerate(author_ids))
        assert len(inserts) == 1
    finally:
        ledger.close()


@pytest.mark.asyncio
async def test_target_chip_treats_author_name_as_text(tmp_path):
    rows = author_rows(1)
    rows[0]['name'] = '<img src=x onerror=alert(1)> & 作者'
    services, client, view = make(tmp_path, rows)
    try:
        await view.reload()
        view.select_all_shown()
        chip = view._chips['1001']['row']
        content = chip.default_slot.children[0].content

        class Reader(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tags, self.text = [], []

            def handle_starttag(self, tag, attrs):
                self.tags.append(tag)

            def handle_data(self, data):
                self.text.append(data)

        reader = Reader()
        reader.feed(content)
        assert reader.tags == ['div', 'div']
        assert reader.text == [rows[0]['name'], '1001']
    finally:
        finish(services, client)


@pytest.mark.asyncio
async def test_tick_refreshes_only_changed_chips(tmp_path, monkeypatch):
    services, client, view = make(tmp_path, author_rows(100))
    try:
        await view.reload()
        view.select_all_shown()
        view.progress.target_ids = view.target_ids()
        calls = []
        original = view._chip_status
        monkeypatch.setattr(view, '_chip_status', lambda uid: (calls.append(uid), original(uid))[1])
        view._displayed_handle = RunHandle('1' * 32, ACCOUNT)
        view._events.put({'event': 'author_start', 'author_id': '1001', 'handle': view._displayed_handle})
        view.tick()
        assert calls == ['1001']
    finally:
        finish(services, client)


@pytest.mark.asyncio
async def test_resuming_reconciles_chips_outside_new_run(tmp_path):
    services, client, view = make(tmp_path, author_rows(3))
    try:
        await view.reload()
        view.select_all_shown()
        view.progress = U.RunProgress(['1001', '1002', '1003'])
        view.progress.apply({'event': 'author_done', 'author_id': '1001'})
        view.progress.apply({'event': 'author_failed', 'author_id': '1002'})
        view.refresh_chip_status()
        assert view._chips['1001']['status'].text == '完了'
        assert view._chips['1002']['status'].text == '失敗'
        ledger = services.batch_run_ledger
        prior = ledger.begin_run('authors', 'manual', 'both', ('1002', '1003'), account_id=ACCOUNT)
        ledger.set_run_state(prior, 'stopped')
        view.refresh_resumable()
        assert await view.resume_interrupted()
        assert view._chips['1001']['status'].text == '待機'
        assert view._chips['1002']['status'].text == '待機'
    finally:
        finish(services, client)


@pytest.mark.asyncio
@pytest.mark.usefixtures('collect_prior_view_objects')
@pytest.mark.parametrize('count', [5000, 20000])
async def test_large_run_start_and_active_tick(tmp_path, count):
    services, client, view = make(tmp_path, author_rows(count), hold=True)
    try:
        await view.reload()
        # Prepare the same targets as page-by-page selection without timing hundreds of UI renders.
        view.targets = U.add_targets_bulk(view.targets, view.shown_authors())
        view.after_targets_changed()
        assert len(view.targets) == count
        started = time.perf_counter()
        assert await view.run()
        elapsed = time.perf_counter() - started
        assert len(view.progress.target_ids) == count
        view._events.put({'event': 'author_start', 'author_id': '1001', 'handle': view._displayed_handle})
        view._events.put({'event': 'work_progress', 'author_id': '1001', 'done': 0, 'queued': 2,
                          'handle': view._displayed_handle})
        started = time.perf_counter()
        view.tick()
        tick = time.perf_counter() - started
        assert view.progress.current == '1001'
        print(f'count={count} run={elapsed:.3f}s tick={tick:.3f}s')
        assert elapsed < 1.0
        assert tick < 1.0
    finally:
        finish(services, client)
