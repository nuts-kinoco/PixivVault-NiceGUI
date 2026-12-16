"""D2 queue regression: row action buttons match original Flet icons and tooltips."""
from __future__ import annotations

import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.ui.job_views import QueueView
from pixivvault_nicegui.ui.theme import CSS

EXPECTED_QUEUE_ACTIONS = (
    ("pause", "pause", "一時停止"),
    ("resume", "play_arrow", "再開"),
    ("stop", "stop", "停止"),
    ("delete", "delete_outline", "削除"),
)

EXPECTED_FAILED_ACTIONS = (
    ("retry", "refresh", "再試行"),
    ("delete", "close", "キューから削除"),
)


def _tooltip_texts(element) -> list[str]:
    return [child.text for child in element.descendants() if isinstance(child, ui.tooltip)]


@pytest.mark.asyncio
async def test_queue_row_actions_use_original_icons_and_tooltips(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    started = Event()
    release = Event()

    def runner(job, controls):
        started.set()
        while not release.is_set():
            controls.checkpoint()
            release.wait(0.02)
        return "done-receipt"

    service = JobService(runner, storage=tmp_path / "jobs.sqlite")
    client = Client(ui.page("/_d2_queue_action_icons"))
    view = None
    try:
        queued = service.enqueue("demo", "401", title="テスト作品")
        assert started.wait(5), "job runner did not start"
        with client:
            view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None))
            row = view.rows[queued.job_id]
            assert tuple(row["buttons"]) == tuple(action for action, _, _ in EXPECTED_QUEUE_ACTIONS)
            for action, icon, label in EXPECTED_QUEUE_ACTIONS:
                button = row["buttons"][action]
                assert button.text == ""
                assert button.props.get("icon") == icon
                assert button.props.get("aria-label") == label
                assert button.props.get("data-testid") == f"job-{action}"
                assert button.props.get("data-action") == action
                assert "pv-hit28" in button.classes
                assert _tooltip_texts(button) == [label]

            def event_for(action_name: str):
                btn = view.rows[queued.job_id]["buttons"][action_name]
                return SimpleNamespace(args={
                    "id": queued.job_id,
                    "action": action_name,
                    "revision": btn.props["data-revision"],
                    "controlRevision": btn.props["data-control-revision"],
                    "epoch": str(view.epoch),
                    "viewGeneration": str(view.view_generation),
                })

            await view._action_event(event_for("pause"))
            snap = next(item for item in service.snapshot() if item.job_id == queued.job_id)
            assert snap.state == "paused"

            await view._action_event(event_for("resume"))
            snap = next(item for item in service.snapshot() if item.job_id == queued.job_id)
            assert snap.state in ("queued", "running")

            await view._action_event(event_for("stop"))
            async with asyncio.timeout(5):
                while True:
                    snap = next(item for item in service.snapshot() if item.job_id == queued.job_id)
                    if snap.state == "stopped":
                        break
                    await asyncio.sleep(0.02)
            assert snap.state == "stopped"

            view.refresh()
            delete_btn = view.rows[queued.job_id]["buttons"]["delete"]
            deleted = await view.command(
                queued.job_id,
                "delete",
                int(delete_btn.props["data-revision"]),
                str(view.epoch),
                int(delete_btn.props["data-control-revision"]),
            )
            assert deleted is True
            assert all(item.job_id != queued.job_id for item in service.snapshot())
    finally:
        release.set()
        if view is not None:
            view.close()
        client.delete()
        service.close()


@pytest.mark.asyncio
async def test_failed_queue_row_actions_use_icons_and_tooltips(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    attempts = {"count": 0}
    done_second = Event()

    def runner(job, controls):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("synthetic failure")
        done_second.set()
        return "retried-receipt"

    service = JobService(runner, storage=tmp_path / "failed-jobs.sqlite")
    client = Client(ui.page("/_d2_failed_action_icons"))
    view = None
    try:
        job = service.enqueue("demo", "402", title="失敗作品")
        async with asyncio.timeout(5):
            while True:
                snap = next(item for item in service.snapshot() if item.job_id == job.job_id)
                if snap.state == "error":
                    break
                await asyncio.sleep(0.02)

        with client:
            view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None), failed_only=True)
            row = view.rows[job.job_id]
            assert tuple(row["buttons"]) == tuple(action for action, _, _ in EXPECTED_FAILED_ACTIONS)
            for action, icon, label in EXPECTED_FAILED_ACTIONS:
                button = row["buttons"][action]
                assert button.text == ("再試行" if action == "retry" else "")
                assert button.props.get("icon") == icon
                assert button.props.get("aria-label") == label
                assert button.props.get("data-testid") == f"job-{action}"
                assert button.props.get("data-action") == action
                assert "pv-hit28" in button.classes
                assert _tooltip_texts(button) == [label]

            retry_btn = row["buttons"]["retry"]
            await view._action_event(SimpleNamespace(args={
                "id": job.job_id,
                "action": "retry",
                "revision": retry_btn.props["data-revision"],
                "controlRevision": retry_btn.props["data-control-revision"],
                "epoch": str(view.epoch),
                "viewGeneration": str(view.view_generation),
            }))
            assert done_second.wait(5), "retried job did not run"
            async with asyncio.timeout(5):
                while True:
                    snap = next(item for item in service.snapshot() if item.job_id == job.job_id)
                    if snap.state == "done":
                        break
                    await asyncio.sleep(0.02)
            assert snap.state == "done"
    finally:
        if view is not None:
            view.close()
        client.delete()
        service.close()


def test_queue_row_action_icon_styles_and_hit_areas():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 640, "height": 400})
            page.set_content(
                """<style>
                .row{display:flex;align-items:center}
                .column{display:flex;flex-direction:column}
                .q-btn{display:inline-flex;align-items:center;justify-content:center;border:0;background:transparent}
                .q-icon{display:inline-flex;align-items:center;justify-content:center;font-size:1.715em;width:1em;height:1em;overflow:hidden}
                """ + CSS + """</style>
                <div class="pv-queue-view" style="width:600px">
                  <div class="row pv-job-row">
                    <div class="column pv-job-description">
                      <div class="row pv-job-head">
                        <span class="pv-job-title">Synthetic Author</span>
                        <span class="pv-job-state">完了</span>
                        <span class="pv-job-progress-count">1/1</span>
                        <span class="pv-job-id-seat">作者 2001 · 作品 401</span>
                        <span class="row pv-job-actions">
                          <button class="q-btn pv-hit28" data-testid="job-pause" aria-label="一時停止"><i class="q-icon">pause</i></button>
                          <button class="q-btn pv-hit28" data-testid="job-resume" aria-label="再開"><i class="q-icon">play_arrow</i></button>
                          <button class="q-btn pv-hit28" data-testid="job-stop" aria-label="停止"><i class="q-icon">stop</i></button>
                          <button class="q-btn pv-hit28" data-testid="job-delete" aria-label="削除"><i class="q-icon">delete_outline</i></button>
                        </span>
                      </div>
                    </div>
                  </div>
                </div>"""
            )
            muted = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--pv-muted').trim()")
            assert muted
            for action, icon, label in EXPECTED_QUEUE_ACTIONS:
                btn = page.get_by_test_id(f"job-{action}")
                metrics = btn.evaluate("""el => {
                    const iconEl = el.querySelector('.q-icon');
                    const style = getComputedStyle(el);
                    const iconStyle = getComputedStyle(iconEl);
                    const {x, y, width, height} = el.getBoundingClientRect();
                    const cx = x + width / 2, cy = y + height / 2;
                    const hitOk = [[-13, 0], [13, 0], [0, -13], [0, 13]].every(([dx, dy]) =>
                        el.contains(document.elementFromPoint(cx + dx, cy + dy)));
                    return {
                        ariaLabel: el.getAttribute('aria-label'),
                        minWidth: style.minWidth,
                        color: style.color,
                        iconFontSize: iconStyle.fontSize,
                        hitOk,
                    };
                }""")
                assert metrics["ariaLabel"] == label
                assert metrics["iconFontSize"] == "15px"
                assert metrics["minWidth"] == "28px"
                assert metrics["hitOk"] is True
            page.set_viewport_size({"width": 800, "height": 600})
            assert page.locator(".pv-job-title").bounding_box()["width"] >= 64
            actions_box = page.locator(".pv-job-actions").bounding_box()
            assert actions_box["x"] + actions_box["width"] <= 610
        finally:
            browser.close()
