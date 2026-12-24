"""UC-036/037 acceptance tests: reorder queued download jobs forward/backward."""
from __future__ import annotations

import asyncio
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.ui.job_views import QueueView


def _await_condition(service: JobService, predicate, timeout: float = 5.0) -> None:
    with service._condition:
        assert service._condition.wait_for(predicate, timeout=timeout), "job service condition timed out"


def _order_event(view: QueueView, job_id: str, action: str):
    btn = view.rows[job_id]["order_buttons"][action]
    return SimpleNamespace(args={
        "id": job_id,
        "action": action,
        "revision": btn.props["data-revision"],
        "controlRevision": btn.props["data-control-revision"],
        "epoch": str(view.epoch),
        "viewGeneration": str(view.view_generation),
    })


def test_queue_rows_keep_the_stored_format_and_old_rows_sort_oldest(tmp_path):
    from contextlib import closing
    from pixivvault_nicegui.job_service import job_created_order
    from test_managed_download_services import terminal

    path = tmp_path / 'old.sqlite'
    with closing(JobService(lambda *_: 'saved', path)) as jobs:
        first = jobs.enqueue('novel-export', '123:EPUB', operation_id='first')
        terminal(jobs, first.job_id)
        second = jobs.enqueue('novel-export', '124:EPUB', operation_id='second')
        terminal(jobs, second.job_id)
    assert job_created_order(second.job_id) > job_created_order(first.job_id) > 0
    assert job_created_order('0123456789ab4def8123456789abcdef') == 0
    assert job_created_order('short') == job_created_order('z' * 12 + '7' + 'z' * 19) == 0
    with closing(sqlite3.connect(path)) as db, db:
        keys = {row[0] for row in db.execute("SELECT key FROM jobs, json_each(jobs.payload)")}
        assert keys == {'job_id', 'kind', 'target_id', 'title', 'state', 'done', 'total', 'revision',
                        'attempt', 'error_code', 'result', 'paused_from', 'control_revision'}
        db.execute("UPDATE jobs SET payload=json_set(payload, '$.enqueued_ns', 1)")
    with closing(JobService(lambda *_: pytest.fail('unexpected replay'), path)) as jobs:
        assert {job.job_id for job in jobs.snapshot()} == {first.job_id, second.job_id}
        assert jobs.enqueue('novel-export', '123:EPUB', operation_id='first').job_id == first.job_id


@pytest.mark.asyncio
async def test_new_completed_novel_precedes_old_images_across_pages_and_restart(tmp_path, monkeypatch):
    from contextlib import closing
    from pixivvault_nicegui.media_jobs import MediaJobs
    from test_managed_download_services import terminal

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    client = Client(ui.page('/_queue_novel_history'))

    def runner(job, context):
        return 'saved'

    try:
        for restart in (False, True):
            with closing(JobService(runner, tmp_path / 'images.sqlite')) as images, \
                    closing(JobService(runner, tmp_path / 'novels.sqlite')) as novels:
                if not restart:
                    for number in range(QueueView.PAGE_SIZE):
                        image = images.enqueue('pixiv-illust', str(100 + number))
                        terminal(images, image.job_id)
                    novel = novels.enqueue('novel-export', '123:EPUB', '小説')
                    terminal(novels, novel.job_id)
                services = SimpleNamespace(jobs=MediaJobs(images, novels), artworks=(), queue_log=None)
                with client, closing(QueueView(services)) as view:
                    assert next(iter(view.rows)) == novel.job_id
                    if restart:
                        latest = images.enqueue('pixiv-illust', '999')
                        terminal(images, latest.job_id)
                        view.refresh()
                        assert list(view.rows)[:2] == [latest.job_id, novel.job_id]
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_move_second_queued_forward_changes_display_and_execution_order(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    blocker_started = Event()
    release_blocker = Event()
    executed: list[str] = []

    def runner(job, controls):
        executed.append(job.target_id)
        if job.target_id == "000":
            blocker_started.set()
            while not release_blocker.is_set():
                controls.checkpoint()
                release_blocker.wait(0.02)
        return f"receipt-{job.target_id}"

    service = JobService(runner, storage=tmp_path / "order.sqlite")
    client = Client(ui.page("/_uc036_037_order"))
    view = None
    try:
        running = service.enqueue("demo", "000", title="実行中作品")
        assert blocker_started.wait(5), "running job did not start"
        first = service.enqueue("demo", "101", title="作品1")
        second = service.enqueue("demo", "102", title="作品2")
        third = service.enqueue("demo", "103", title="作品3")

        with client:
            view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None))
            assert list(view.rows) == [running.job_id, first.job_id, second.job_id, third.job_id]

            # 実行中ジョブでは移動ボタンは非表示・無効
            running_row = view.rows[running.job_id]
            for action in ("move_up", "move_down"):
                assert running_row["order_wraps"][action].visible is False
                assert running_row["order_buttons"][action].enabled is False
                assert "待機中" in running_row["order_tooltips"][action].text

            # 先頭・中間・末尾のボタン状態とツールチップ理由
            assert view.rows[first.job_id]["order_buttons"]["move_up"].enabled is False
            assert "先頭" in view.rows[first.job_id]["order_tooltips"]["move_up"].text
            assert view.rows[first.job_id]["order_buttons"]["move_down"].enabled is True

            assert view.rows[second.job_id]["order_buttons"]["move_up"].enabled is True
            assert view.rows[second.job_id]["order_buttons"]["move_down"].enabled is True

            assert view.rows[third.job_id]["order_buttons"]["move_up"].enabled is True
            assert view.rows[third.job_id]["order_buttons"]["move_down"].enabled is False
            assert "末尾" in view.rows[third.job_id]["order_tooltips"]["move_down"].text

            # 2件目を前へ移動 (UC-036)
            await view._action_event(_order_event(view, second.job_id, "move_up"))
            assert list(view.rows) == [running.job_id, second.job_id, first.job_id, third.job_id]
            assert view.rows[second.job_id]["order_buttons"]["move_up"].enabled is False
            assert "先頭" in view.rows[second.job_id]["order_tooltips"]["move_up"].text
            assert view.rows[first.job_id]["order_buttons"]["move_up"].enabled is True
            assert view.rows[first.job_id]["order_buttons"]["move_down"].enabled is True

            # 後ろへ移動 (UC-037): 1件目(second)を後ろへ戻し、もう一度前へ
            await view._action_event(_order_event(view, second.job_id, "move_down"))
            assert list(view.rows) == [running.job_id, first.job_id, second.job_id, third.job_id]
            await view._action_event(_order_event(view, second.job_id, "move_up"))
            assert list(view.rows) == [running.job_id, second.job_id, first.job_id, third.job_id]

        # 実行中を解放すると変更後の取り出し順で実行される
        release_blocker.set()
        _await_condition(
            service,
            lambda: all(j.state == "done" for j in service.snapshot()) and len(service.snapshot()) == 4,
        )
        assert executed == ["000", "102", "101", "103"]
    finally:
        release_blocker.set()
        if view is not None:
            view.close()
        client.delete()
        service.close()


def test_non_queued_jobs_cannot_move_and_are_untouched(tmp_path):
    blocker_started = Event()
    release_blocker = Event()
    executed: list[str] = []

    def runner(job, controls):
        executed.append(job.target_id)
        if job.target_id == "run":
            blocker_started.set()
            while not release_blocker.is_set():
                controls.checkpoint()
                release_blocker.wait(0.02)
        elif job.target_id == "err":
            raise RuntimeError("synthetic failure")
        return f"receipt-{job.target_id}"

    service = JobService(runner, storage=tmp_path / "states.sqlite")
    try:
        done_job = service.enqueue("demo", "ok", title="完了済み")
        _await_condition(service, lambda: any(j.job_id == done_job.job_id and j.state == "done" for j in service.snapshot()))
        err_job = service.enqueue("demo", "err", title="失敗済み")
        _await_condition(service, lambda: any(j.job_id == err_job.job_id and j.state == "error" for j in service.snapshot()))

        running = service.enqueue("demo", "run", title="実行中")
        assert blocker_started.wait(5), "running job did not start"

        q1 = service.enqueue("demo", "q1", title="待機1")
        paused = service.enqueue("demo", "p1", title="一時停止")
        assert service.control(paused.job_id, "pause")
        q2 = service.enqueue("demo", "q2", title="待機2")
        stopped = service.enqueue("demo", "s1", title="停止")
        assert service.control(stopped.job_id, "stop")
        q3 = service.enqueue("demo", "q3", title="待機3")

        before_by_id = {j.job_id: j for j in service.snapshot()}

        # 実行中・完了・エラー・一時停止・停止中は移動不可
        for non_queued in (running, done_job, err_job, paused, stopped):
            assert service.control(non_queued.job_id, "move_up") is False
            assert service.control(non_queued.job_id, "move_down") is False

        # 先頭の前へ・末尾の後ろへも移動不可
        assert service.control(q1.job_id, "move_up") is False
        assert service.control(q3.job_id, "move_down") is False

        # 途中に paused が挟まっていても q2 を q1 の前へ移せる
        assert service.control(q2.job_id, "move_up") is True

        # 古い control_revision での操作は拒否される
        assert service.control(q2.job_id, "move_down", expected_control_revision=q2.control_revision) is False

        # 他状態のジョブは状態・リビジョンとも無傷
        after_by_id = {j.job_id: j for j in service.snapshot()}
        for unchanged in (running, done_job, err_job, paused, stopped, q3):
            assert after_by_id[unchanged.job_id] == before_by_id[unchanged.job_id]

        # 解放すると q2 -> q1 -> q3 の順で実行され、paused は取り出されない
        release_blocker.set()
        _await_condition(
            service,
            lambda: all(
                any(j.job_id == target.job_id and j.state == "done" for j in service.snapshot())
                for target in (running, q1, q2, q3)
            ),
        )
        assert executed == ["ok", "err", "run", "q2", "q1", "q3"]
        final_by_id = {j.job_id: j for j in service.snapshot()}
        assert final_by_id[paused.job_id].state == "paused"
        assert final_by_id[stopped.job_id].state == "stopped"
    finally:
        release_blocker.set()
        service.close()


def test_reordered_queue_persists_across_restart(tmp_path):
    store_path = tmp_path / "persist-order.sqlite"
    blocker_started = Event()
    release_blocker = Event()

    def runner(job, controls):
        if job.target_id == "000":
            blocker_started.set()
            while not release_blocker.is_set():
                controls.checkpoint()
                release_blocker.wait(0.02)
        return f"receipt-{job.target_id}"

    service = JobService(runner, storage=store_path)
    try:
        running = service.enqueue("demo", "000", title="実行中")
        assert blocker_started.wait(5), "running job did not start"
        first = service.enqueue("demo", "201", title="作品A")
        second = service.enqueue("demo", "202", title="作品B")
        third = service.enqueue("demo", "203", title="作品C")

        assert service.control(second.job_id, "move_up") is True
        # SQLite に移動後の ordinal 順が書き込まれていること
        with sqlite3.connect(store_path) as db:
            db_order = [row[0] for row in db.execute("SELECT job_id FROM jobs ORDER BY ordinal")]
        assert db_order == [running.job_id, second.job_id, first.job_id, third.job_id]
    finally:
        release_blocker.set()
        service.close()

    # 再起動後も順序が維持され、再試行時の取り出し順も保たれる
    restarted_executed: list[str] = []
    restart_gate_started = Event()
    restart_gate_release = Event()

    def restarted_runner(job, controls):
        restarted_executed.append(job.target_id)
        if job.target_id == "gate":
            restart_gate_started.set()
            while not restart_gate_release.is_set():
                controls.checkpoint()
                restart_gate_release.wait(0.02)
        return f"restarted-{job.target_id}"

    reopened = JobService(restarted_runner, storage=store_path)
    try:
        ordinal_order = [j.job_id for j in reversed(reopened.snapshot())]
        assert ordinal_order == [running.job_id, second.job_id, first.job_id, third.job_id]

        # 中断扱いになった3件を順に再試行対象へ戻しても B -> A -> C の順序が維持される
        for jid in (second.job_id, first.job_id, third.job_id):
            assert reopened.reconcile_interrupted(jid) is True

        gate = reopened.enqueue("demo", "gate", title="待機ゲート")
        assert restart_gate_started.wait(5), "restart gate job did not start"

        # 登録順ではなく逆順で retry を呼んでも、永続化された ordinal 順 (B -> A -> C) で取り出される
        for jid in (third.job_id, first.job_id, second.job_id):
            assert reopened.control(jid, "retry") is True

        restart_gate_release.set()
        _await_condition(
            reopened,
            lambda: all(
                any(j.job_id == jid and j.state == "done" for j in reopened.snapshot())
                for jid in (gate.job_id, second.job_id, first.job_id, third.job_id)
            ),
        )
        assert restarted_executed == ["gate", "202", "201", "203"]
    finally:
        restart_gate_release.set()
        reopened.close()


@pytest.mark.asyncio
async def test_order_buttons_hidden_in_selection_mode_and_absent_in_failed_view(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    blocker_started = Event()
    release_blocker = Event()

    def runner(job, controls):
        if job.target_id == "err":
            raise RuntimeError("synthetic error")
        if job.target_id == "run":
            blocker_started.set()
            while not release_blocker.is_set():
                controls.checkpoint()
                release_blocker.wait(0.02)
        return "ok"

    service = JobService(runner, storage=tmp_path / "ui-modes.sqlite")
    client = Client(ui.page("/_uc036_037_modes"))
    queue_view = None
    failed_view = None
    try:
        err = service.enqueue("demo", "err", title="失敗")
        _await_condition(service, lambda: any(j.job_id == err.job_id and j.state == "error" for j in service.snapshot()))
        running = service.enqueue("demo", "run", title="実行中")
        assert blocker_started.wait(5)
        q1 = service.enqueue("demo", "q1", title="待機1")
        q2 = service.enqueue("demo", "q2", title="待機2")

        with client:
            queue_view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None))
            assert queue_view.rows[q1.job_id]["order_wraps"]["move_up"].visible is True
            assert queue_view.rows[q1.job_id]["order_wraps"]["move_down"].visible is True
            assert queue_view.rows[q2.job_id]["order_buttons"]["move_up"].props.get("icon") == "arrow_upward"
            assert queue_view.rows[q2.job_id]["order_buttons"]["move_down"].props.get("icon") == "arrow_downward"
            assert "pv-hit28" in queue_view.rows[q2.job_id]["order_buttons"]["move_up"].classes

            # 選択モード中は非表示
            queue_view.enter_selection()
            assert queue_view.rows[q1.job_id]["order_wraps"]["move_up"].visible is False
            assert queue_view.rows[q1.job_id]["order_wraps"]["move_down"].visible is False
            queue_view.exit_selection()
            assert queue_view.rows[q1.job_id]["order_wraps"]["move_up"].visible is True

            # 失敗リストには順序変更ボタンがない
            failed_view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None), failed_only=True)
            assert failed_view.rows[err.job_id]["order_buttons"] == {}
    finally:
        release_blocker.set()
        if queue_view is not None:
            queue_view.close()
        if failed_view is not None:
            failed_view.close()
        client.delete()
        service.close()


@pytest.mark.asyncio
async def test_boundary_state_updates_when_first_queued_leaves_and_storage_error_rolls_back(tmp_path, monkeypatch):
    from pixivvault_nicegui.job_service import JobStorageError

    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    blocker_started = Event()
    release_blocker = Event()

    def runner(job, controls):
        if job.target_id == "run":
            blocker_started.set()
            while not release_blocker.is_set():
                controls.checkpoint()
                release_blocker.wait(0.02)
        return "ok"

    service = JobService(runner, storage=tmp_path / "edge.sqlite")
    client = Client(ui.page("/_uc036_037_edges"))
    view = None
    try:
        running = service.enqueue("demo", "run", title="実行中")
        assert blocker_started.wait(5)
        q1 = service.enqueue("demo", "q1", title="待機1")
        q2 = service.enqueue("demo", "q2", title="待機2")

        with client:
            view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None))
            # q2 は当初 2件目なので上矢印が有効、下矢印は無効
            assert view.rows[q2.job_id]["order_buttons"]["move_up"].enabled is True
            assert view.rows[q2.job_id]["order_buttons"]["move_down"].enabled is False

            # 永続化失敗時は例外を返し、メモリ上の順序は移動前のまま維持される
            real_write = service._store.write

            def fail_write(jobs, operations, retired=frozenset()):
                raise JobStorageError("synthetic write failure")

            service._store.write = fail_write
            try:
                with pytest.raises(JobStorageError):
                    service.control(q2.job_id, "move_up")
            finally:
                service._store.write = real_write
            assert [j.job_id for j in reversed(service.snapshot())] == [running.job_id, q1.job_id, q2.job_id]

            # 先頭の q1 が一時停止すると、q2 は revision 不変のまま先頭かつ末尾へ更新される
            assert service.control(q1.job_id, "pause") is True
            view.refresh()
            assert view.rows[q2.job_id]["order_buttons"]["move_up"].enabled is False
            assert "先頭" in view.rows[q2.job_id]["order_tooltips"]["move_up"].text
            assert view.rows[q2.job_id]["order_buttons"]["move_down"].enabled is False
            assert "末尾" in view.rows[q2.job_id]["order_tooltips"]["move_down"].text
    finally:
        release_blocker.set()
        if view is not None:
            view.close()
        client.delete()
        service.close()
