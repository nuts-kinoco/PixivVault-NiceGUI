"""E-A: 元(Flet版 gui.py:2183,2264-2297)の「学習状況のリセット」の復元。"""
import asyncio
import sqlite3
from types import SimpleNamespace
import pytest
from pixivvault_nicegui.fixtures import generate_demo_artworks
from pixivvault_nicegui.learning import Judgment
from pixivvault_nicegui.learning_repository import LearningConflict
from pixivvault_nicegui.learning_service import LearningService


@pytest.fixture
async def service(tmp_path):
    s = LearningService(tmp_path / 'learning', generate_demo_artworks(4))
    try:
        yield s
    finally:
        await asyncio.to_thread(s.close)


async def test_reset_clears_history_and_counts(service):
    session = await service.open_session()
    await service.record(session.session_id, Judgment('demo-0001', 'like', 'a'))
    await service.record(session.session_id, Judgment('demo-0002', 'hate', 'b'))
    assert await service.judged_count() == 2
    result = await service.reset_learning()
    assert result['history'] == 2
    assert await service.judged_count() == 0
    review = await service.review_snapshot(session.session_id)
    assert review['rows'] == [] and review['tags'] == {} and review['authors'] == {}


async def test_reset_discards_review_undo_tombstones_and_undo_stack(service):
    main = await service.open_session()
    review = await service.open_session()
    await service.record(main.session_id, Judgment('demo-0001', 'like', 'a'))
    row = (await service.review_snapshot(review.session_id))['rows'][0]
    await service._wait(service.submit_review_undo(review.session_id, row['work_id'], row['revision'], 'undo'))
    await service.record(main.session_id, Judgment('demo-0002', 'like', 'b'))
    await service.reset_learning()
    # review-undone judgment must not be resurrected by a stale redo
    with pytest.raises(KeyError):
        await service._wait(service.submit_review_restore(review.session_id, 'undo', 'redo'))
    # the pre-reset undo stack must not revert anything
    with pytest.raises((LearningConflict, ValueError)):
        await service.revert(main.session_id, Judgment('demo-0002', 'like', 'b'), 'old-undo')
    assert await service.judged_count() == 0


async def test_reset_count_check_serializes_with_another_sqlite_writer(service):
    from pixivvault_nicegui.legacy.database import DiscoveryResetConflict

    session = await service.open_session()
    await service.record(session.session_id, Judgment('demo-0001', 'like', 'first'))
    writer = sqlite3.connect(service.sandbox_root / 'learning.sqlite3', isolation_level=None, timeout=5)
    try:
        writer.execute('BEGIN IMMEDIATE')
        writer.execute("INSERT INTO discovery_swipe_history(work_id, verdict) VALUES ('demo-0002', 'hate')")
        pending = service.submit_reset(expected_count=1)
        await asyncio.sleep(.1)
        assert not pending.done()
        writer.execute('COMMIT')
        with pytest.raises(DiscoveryResetConflict):
            await service._wait(pending)
        assert await service.judged_count() == 2
    finally:
        if writer.in_transaction:
            writer.execute('ROLLBACK')
        writer.close()


async def test_conditional_reset_survives_cancellation_after_acceptance(service):
    from threading import Event

    session = await service.open_session()
    await service.record(session.session_id, Judgment('demo-0001', 'like', 'first'))
    entered, release = Event(), Event()
    original = service._reset

    def blocked(*, expected_count=None):
        entered.set()
        assert release.wait(5)
        return original(expected_count=expected_count)

    service._reset = blocked
    pending = service.submit_reset(expected_count=1)
    waiter = asyncio.create_task(service._wait(pending))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        async with asyncio.timeout(5):
            while not pending.done():
                await asyncio.sleep(.01)
        assert pending.result()['history'] == 1
        assert await service.judged_count() == 0
        assert service.reset_revision == 1
    finally:
        release.set()


async def test_reset_is_durable_across_reopen(tmp_path):
    s = LearningService(tmp_path / 'learning', generate_demo_artworks(3))
    try:
        session = await s.open_session()
        await s.record(session.session_id, Judgment('demo-0001', 'like', 'a'))
        await s.reset_learning()
    finally:
        await asyncio.to_thread(s.close)
    s = LearningService(tmp_path / 'learning', generate_demo_artworks(3))
    try:
        assert await s.judged_count() == 0
        assert (await s.open_session()).judged_ids == frozenset()
    finally:
        await asyncio.to_thread(s.close)


async def test_history_export_rows_match_original_columns(service):
    session = await service.open_session()
    await service.record(session.session_id, Judgment('demo-0001', 'superLike', 'a'))
    rows = await service.judgment_export_rows()
    assert [r['work_id'] for r in rows] == ['demo-0001'] and rows[0]['verdict'] == 'superLike'


async def _view(tmp_path, monkeypatch, name, *, prefs=None):
    from nicegui import Client, ui, core
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.learning_view import LearningView
    s = ApplicationServices(3, learning_sandbox=tmp_path / 'learning', preferences_root=prefs)
    client = Client(ui.page('/' + name))
    return s, client, LearningView


async def test_reset_dialog_text_gate_and_execution(tmp_path, monkeypatch):
    s, client, LearningView = await _view(tmp_path, monkeypatch, 'e-reset')
    try:
        with client:
            v = LearningView(s)
            from pixivvault_nicegui.ui.learning_reset import LearningResetView
            from pixivvault_nicegui.ui.preferences_view import PreferencesView

            preferences = PreferencesView(s.preferences, build_learning_reset=lambda is_open:
                                          LearningResetView(v, v.storage, is_open=is_open))
            preferences.open()
            r = preferences.learning_reset
            assert not v.active
            assert r.item_label.text == '学習状況のリセット'
            assert r.button.text == '学習状況をリセット'
            assert 'pv-warning-action' in r.button.classes and r.button.props.get('outline')
            assert 'pv-btn-danger' in r.execute_button.classes
            assert r.execute_button.props.get('color') is None
            await r.refresh()
            assert r.desc.text == 'まだ判定がありません。'
            assert not r.button.enabled
            session = await s.learning.open_session()
            for i, c in enumerate(('like', 'hate', 'skip'), 1):
                await s.learning.record(session.session_id, Judgment(f'demo-000{i}', c, f'o{i}'))
            await r.refresh()
            assert r.desc.text == (
                'これまでの判定（3枚）と、そこから学んだ好みの傾向を消します。'
                'おすすめタブの「あなたがSuperLikeした作品」の一覧と、閲覧履歴に付いている判定バッジ、'
                'ランキングの「合わない を除外」も一緒に空になります。閲覧履歴そのものと、'
                '「出さない」に登録した作品や作者は消えません。')
            assert r.button.enabled
            await r.open()
            assert r.title.text == '学習状況のリセット（判定 3枚）'
            assert r.warning.text == '削除すると元に戻せません。件数を入力すると「学習状況をリセット」が押せます。'
            assert r.confirm.props['label'] == '件数を入力'
            assert not r.execute_button.enabled
            r.confirm.set_value('2')
            assert not r.execute_button.enabled
            r.confirm.set_value('abc')
            assert not r.execute_button.enabled
            await r.execute()  # gate: refuses while locked
            assert await s.learning.judged_count() == 3
            r.confirm.set_value('3')
            assert r.execute_button.enabled
            await r.execute()
            assert await s.learning.judged_count() == 0
            assert r.notice.text == '学習状況: リセットしました'
            assert r.desc.text == 'まだ判定がありません。'
            assert not r.dialog.value
            preferences.close()
            v.close()
    finally:
        s.close()
        client.delete()


async def test_reset_failure_keeps_data_and_shows_no_raw_error(tmp_path, monkeypatch):
    s, client, LearningView = await _view(tmp_path, monkeypatch, 'e-reset-fail')
    try:
        with client:
            v = LearningView(s)
            from pixivvault_nicegui.ui.learning_reset import LearningResetView
            from pixivvault_nicegui.ui.preferences_view import PreferencesView

            preferences = PreferencesView(s.preferences, build_learning_reset=lambda is_open:
                                          LearningResetView(v, v.storage, is_open=is_open))
            preferences.open()
            r = preferences.learning_reset
            assert not v.active
            session = await s.learning.open_session()
            await s.learning.record(session.session_id, Judgment('demo-0001', 'like', 'o1'))
            await r.refresh()
            await r.open()
            r.confirm.set_value('1')

            def boom(*a, **k):
                raise RuntimeError('private-data')
            original = s.learning._reset
            s.learning._reset = boom
            await r.execute()
            s.learning._reset = original
            assert 'private-data' not in r.notice.text
            assert r.notice.text.startswith('学習状況: リセットに失敗しました')
            assert await s.learning.judged_count() == 1
            preferences.close()
            v.close()
    finally:
        s.close()
        client.delete()


async def test_reset_rejects_count_changed_after_confirmation_opened(tmp_path, monkeypatch):
    services, client, LearningView = await _view(tmp_path, monkeypatch, 'reset-concurrent', prefs=tmp_path / 'prefs')
    try:
        session = await services.learning.open_session()
        await services.learning.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        with client:
            view = LearningView(services)
            async with asyncio.timeout(5):
                while view._storage_busy:
                    await asyncio.sleep(.01)
            from pixivvault_nicegui.ui.learning_reset import LearningResetView
            reset = LearningResetView(view, view.storage, is_open=lambda: True)
            await reset.open()
            assert reset.judged == 1
            reset.confirm.set_value('1')
            assert reset.execute_button.enabled
            await services.learning.record(session.session_id, Judgment('demo-0002', 'hate', 'two'))
            await reset.execute()
            assert await services.learning.judged_count() == 2
            assert {row['work_id'] for row in await services.learning.judgment_export_rows()} == {
                'demo-0001', 'demo-0002'
            }
            assert '変更' in reset.notice.text
            assert reset.judged == 2
            reset.close()
            view.close()
    finally:
        services.close()
        client.delete()


async def test_reset_conflict_reloads_learning_after_another_reset(tmp_path, monkeypatch):
    services, client, LearningView = await _view(tmp_path, monkeypatch, 'reset-concurrent-clear', prefs=tmp_path / 'prefs')
    try:
        session = await services.learning.open_session()
        await services.learning.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        with client:
            view = LearningView(services)
            async with asyncio.timeout(5):
                while view._storage_busy:
                    await asyncio.sleep(.01)
            assert 'demo-0001' not in {item.work_id for item in view.state.artworks}
            from pixivvault_nicegui.ui.learning_reset import LearningResetView
            reset = LearningResetView(view, view.storage, is_open=lambda: True)
            await reset.open()
            reset.confirm.set_value('1')
            await services.learning.reset_learning()
            await reset.execute()
            async with asyncio.timeout(5):
                while view._storage_busy:
                    await asyncio.sleep(.01)
            assert reset.judged == 0
            assert '変更' in reset.notice.text
            assert 'demo-0001' in {item.work_id for item in view.state.artworks}
            reset.close()
            view.close()
    finally:
        services.close()
        client.delete()


async def test_reset_conflict_clears_superlike_count_when_history_is_empty(tmp_path, monkeypatch):
    services, client, LearningView = await _view(tmp_path, monkeypatch, 'reset-superlike-conflict', prefs=tmp_path / 'prefs')
    try:
        with client:
            view = LearningView(services)
            view.set_active(True)
            async with asyncio.timeout(5):
                while view._storage_busy or not view._storage_ready:
                    await asyncio.sleep(.01)
            view._on_loaded(SimpleNamespace(args=view._image_url))
            item = view.state.current_artwork
            assert view.judge('superLike', {'work_id': item.work_id, 'generation': view.state.generation,
                                            'operation_id': 'one'})
            async with asyncio.timeout(5):
                while view.state.saving or view._storage_busy:
                    await asyncio.sleep(.01)
            assert view._superlike_used == 1
            from pixivvault_nicegui.ui.learning_reset import LearningResetView
            reset = LearningResetView(view, view.storage, is_open=lambda: True)
            await reset.open()
            reset.confirm.set_value('1')
            await services.learning.reset_learning()
            await reset.execute()
            assert reset.judged == 0
            assert view._superlike_used == 0
            assert not view.superlike_used_label.visible
            reset.close()
            view.close()
    finally:
        services.close()
        client.delete()


async def test_reset_conflict_after_other_undo_keeps_session_superlike_count(tmp_path, monkeypatch):
    services, client, LearningView = await _view(tmp_path, monkeypatch, 'reset-superlike-undo', prefs=tmp_path / 'prefs')
    try:
        with client:
            view = LearningView(services)
            view.set_active(True)
            async with asyncio.timeout(5):
                while view._storage_busy or not view._storage_ready:
                    await asyncio.sleep(.01)
            view._on_loaded(SimpleNamespace(args=view._image_url))
            item = view.state.current_artwork
            assert view.judge('superLike', {'work_id': item.work_id, 'generation': view.state.generation,
                                            'operation_id': 'one'})
            async with asyncio.timeout(5):
                while view.state.saving or view._storage_busy:
                    await asyncio.sleep(.01)
            from pixivvault_nicegui.ui.learning_reset import LearningResetView
            reset = LearningResetView(view, view.storage, is_open=lambda: True)
            await reset.open()
            reset.confirm.set_value('1')
            other = await services.learning.open_session()
            row = (await services.learning.review_snapshot(other.session_id))['rows'][0]
            await services.learning._wait(services.learning.submit_review_undo(
                other.session_id, row['work_id'], row['revision'], 'undo'))
            await reset.execute()
            assert reset.judged == 0
            assert view._superlike_used == 1
            reset.close()
            view.close()
    finally:
        services.close()
        client.delete()


async def test_settings_learning_count_keeps_learning_dom_unmounted(tmp_path, monkeypatch):
    services, client, _ = await _view(tmp_path, monkeypatch, 'reset-lazy-settings', prefs=tmp_path / 'prefs')
    from pixivvault_nicegui.ui.shell import DemoShell
    try:
        session = await services.learning.open_session()
        await services.learning.record(session.session_id, Judgment('demo-0001', 'like', 'a'))
        with client:
            shell = DemoShell(services)
            shell.open_preferences()
            reset = shell.preferences_view.learning_reset
            assert shell.learning is not None
            assert not shell._learning_slot.props.get('active', False)
            assert await reset.refresh() == 1
            assert reset.button.enabled
            assert not shell._learning_slot.props.get('active', False)
            await reset.open()
            assert reset.parent is shell.learning and reset.dialog.value
            assert reset.parent.storage is reset.storage
            assert not reset.execute_button.enabled
            assert not shell._learning_slot.props.get('active', False)
            shell.show('learning')
            assert shell._learning_slot.props.get('active') is True
            shell.close()
    finally:
        services.close()
        client.delete()


async def test_lazy_reset_shows_restore_state_and_gates_execution(tmp_path, monkeypatch):
    services, client, LearningView = await _view(tmp_path, monkeypatch, 'reset-restore-state', prefs=tmp_path / 'prefs')
    from pixivvault_nicegui.ui.shell import DemoShell
    monkeypatch.setattr(LearningView, 'reload_storage', lambda self, **kwargs: False)
    try:
        session = await services.learning.open_session()
        await services.learning.record(session.session_id, Judgment('demo-0001', 'like', 'a'))
        with client:
            shell = DemoShell(services)
            shell.open_preferences()
            reset = shell.preferences_view.learning_reset
            await reset.open()
            parent = reset.parent
            parent._storage_busy = True
            parent._storage_ready = False
            reset.confirm.set_value('1')
            assert not reset.execute_button.enabled
            assert '読み込' in reset.readiness.text
            parent._storage_busy = False
            reset.sync()
            assert not reset.execute_button.enabled
            assert '再読込' in reset.readiness.text
            parent._storage_ready = True
            reset.sync()
            assert reset.execute_button.enabled
            assert reset.readiness.text == ''
            shell.close()
    finally:
        services.close()
        client.delete()


async def test_reset_before_first_learning_tab_mount_updates_learning_state(tmp_path, monkeypatch):
    services, client, _ = await _view(tmp_path, monkeypatch, 'reset-before-learning-mount', prefs=tmp_path / 'prefs')
    from pixivvault_nicegui.ui.shell import DemoShell
    try:
        session = await services.learning.open_session()
        await services.learning.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        with client:
            shell = DemoShell(services)
            shell.open_preferences()
            view = shell.learning
            reset = shell.preferences_view.learning_reset
            async with asyncio.timeout(5):
                while view._storage_busy or not view._storage_ready:
                    await asyncio.sleep(.01)
            assert not shell._learning_slot.props.get('active', False)
            await reset.open()
            reset.confirm.set_value('1')
            await reset.execute()
            async with asyncio.timeout(5):
                while view._storage_busy:
                    await asyncio.sleep(.01)
            assert await services.learning.judged_count() == 0
            assert 'demo-0001' in {item.work_id for item in view.state.artworks}
            assert not shell._learning_slot.props.get('active', False)
            await shell.preferences_view.finish_editing()
            shell.show('learning')
            assert shell._learning_slot.props.get('active') is True
            assert view.active
            shell.close()
    finally:
        services.close()
        client.delete()


async def test_learning_open_does_not_create_a_second_history_dialog(tmp_path, monkeypatch):
    services, client, _ = await _view(tmp_path, monkeypatch, 'learning-history-lazy', prefs=tmp_path / 'prefs')
    from pixivvault_nicegui.ui.shell import DemoShell
    try:
        with client:
            shell = DemoShell(services)
            shell.show('learning')
            history_dialogs = [element for element in client.elements.values()
                               if element.props.get('data-testid') == 'view-history-dialog']
            assert history_dialogs == [shell.view_history.dialog]
            await shell.open_view_history()
            assert shell.view_history.dialog.value
            shell.close()
    finally:
        services.close()
        client.delete()


async def test_learning_history_updates_header_count_without_polling(tmp_path, monkeypatch):
    services, client, _ = await _view(tmp_path, monkeypatch, 'learning-history-count', prefs=tmp_path / 'prefs')
    from pixivvault_nicegui.ui.shell import DemoShell
    try:
        with client:
            shell = DemoShell(services)
            shell.show('learning')
            await shell.view_history.refresh()
            assert shell.view_history_badge.text == '0'
            await services.learning.record_view('demo-0001')
            await shell.learning.view_history.refresh()
            assert shell.view_history_badge.text == '1'
            shell.close()
    finally:
        services.close()
        client.delete()
