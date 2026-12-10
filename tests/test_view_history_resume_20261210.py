"""UC-58: 履歴から開いたビューアを閉じると、元(Flet)と同じく同じ表示数・スクロール位置の履歴へ戻る。"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView


class _Pin:
    closed = False

    def url(self, wid, page=0, variant="view"):
        return f"/media/{wid}/{page}/{variant}.png"

    def close(self):
        self.closed = True


class _Storage:
    def __init__(self):
        self.rows = [dict(work_id=str(100 + i), title=f"T{i}", author_name="A", open_count=1,
                          last_opened_at="2026-12-01T00:00:00", discovery_verdict=None,
                          thumbnail_url=None) for i in range(80)]

    async def view_history(self):
        return list(self.rows)


async def _settle(view):
    for _ in range(50):
        await asyncio.sleep(0.01)
        if view.opened:
            return


def _make(monkeypatch, name):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    services = SimpleNamespace(
        images=_Pin(), artworks=[Artwork("101", "T1", "A", page_count=1)], closing=False,
        managed_downloads=None, recommendations=None, desktop=None, pixiv_actions=None,
        live_client=None, ranking_source=None)
    parent = SimpleNamespace(
        services=services, root=None, _images=services.images, active=True,
        state=SimpleNamespace(generation=1), discovery=None,
        status=SimpleNamespace(set_text=lambda *_: None),
        _can_open_learning_work=lambda: True, close_dialog_on_open=True)
    client = Client(ui.page(name))
    return client, parent


@pytest.mark.asyncio
async def test_closing_viewer_returns_to_history_with_shown_count_layout_and_scroll(monkeypatch):
    client, parent = _make(monkeypatch, "/_uc58_resume")
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            restored = []
            monkeypatch.setattr(view, "_restore_scroll", lambda tops: restored.append(list(tops)))

            async def fake_capture():
                return [0, 78, 0]
            monkeypatch.setattr(view, "_capture_scroll", fake_capture)
            view.mode = "list"
            await view.open()
            view.load_more()
            assert view.shown == 100 and view.opened

            await view.open_work("101")
            assert not view.dialog.value                           # 作品表示中は履歴を閉じる
            view.hide()                                            # ブラウザーの hide イベント相当
            view.viewer.close_viewer()                             # 利用者がビューアを閉じる
            await _settle(view)
            assert view.opened and view.dialog.value               # 履歴が戻る
            assert view.shown == 100 and view.mode == "list"
            assert restored == [[0, 78, 0]]
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_tab_switch_close_does_not_reopen_history(monkeypatch):
    client, parent = _make(monkeypatch, "/_uc58_noresume")
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            await view.open()
            await view.open_work("101")
            view.forget_resume()                                   # shell.show() の経路
            view.viewer.close_viewer(restore_focus=False)
            await asyncio.sleep(0.2)
            assert not view.dialog.value
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_author_navigation_does_not_reopen_history(monkeypatch):
    from pixivvault_nicegui.ui import viewer_controller
    client, parent = _make(monkeypatch, '/_uc58_author_navigation')
    parent.services.artworks = [Artwork('101', 'synthetic', 'synthetic', author_id='11')]
    shown = []
    async def show(*_):
        shown.append(True)
    monkeypatch.setattr(viewer_controller, 'author_browse_available', lambda *_: True)
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            await view.open()
            await view.open_work('101')
            view.hide()
            view.viewer._author_browser = SimpleNamespace(reader=None, show=show, close=lambda: None)
            await view.viewer._open_author()
            await asyncio.sleep(.2)
            assert shown and not view.dialog.value and view._resume is None
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_shell_tab_switch_closes_history_viewer_without_reopening(monkeypatch):
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.shell import DemoShell
    from pixivvault_nicegui.ui.view_history_view import HeaderHistoryHost
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(2)
    services.artworks = [Artwork('101', 'synthetic', 'synthetic')]
    client = Client(ui.page('/_uc58_real_shell'))
    try:
        with client:
            shell = DemoShell(services)
            if shell.view_history is not None:
                shell.view_history.close()
            storage = _Storage()
            view = ViewHistoryView(HeaderHistoryHost(shell, storage), storage)
            view.timer.cancel()
            view.initial.cancel()
            shell.view_history = view
            await view.open()
            await view.open_work('101')
            view.hide()
            assert view.viewer._viewer_state.viewer_open
            shell.show('ranking')
            await asyncio.sleep(.2)
            assert not view.dialog.value and not view.viewer._viewer_state.viewer_open
            shell.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_restore_scroll_validates_values_and_does_not_walk_background(monkeypatch):
    client, parent = _make(monkeypatch, '/_uc58_scroll_safety')
    scripts = []
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda _: True))
            monkeypatch.setattr(client, 'run_javascript', lambda code, **_: scripts.append(code))
            for invalid in (None, [None], [True], ['bad'], [float('nan')], [-1], [10**1000]):
                view._restore_scroll(invalid)
            assert not scripts
            view._restore_scroll([123.5])
            assert len(scripts) == 1 and '123.5' in scripts[0]
            assert 'parentElement' not in scripts[0]
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_restore_script_waits_for_delayed_layout_and_preserves_background(monkeypatch):
    node = shutil.which('node')
    assert node is not None
    client, parent = _make(monkeypatch, '/_uc58_scroll_delayed')
    scripts = []
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda _: True))
            monkeypatch.setattr(client, 'run_javascript', lambda code, **_: scripts.append(code))
            view._restore_scroll([500])
            harness = r'''
let now=0, queue=[], background={scrollTop:321}, top=0;
const element={isConnected:true,clientHeight:100,parentElement:background,
  get scrollHeight(){return now<500?200:1000},get scrollTop(){return top},
  set scrollTop(v){top=Math.min(v,this.scrollHeight-this.clientHeight)}};
const document={getElementById:()=>element};
const performance={now:()=>now};
const requestAnimationFrame=(fn)=>queue.push([16,fn]);
const setTimeout=(fn,delay)=>queue.push([delay,fn]);
SCRIPT
while(queue.length){let [delay,fn]=queue.shift();now+=delay;fn();if(now>3000)break;}
if(top!==500 || background.scrollTop!==321 || now<500)process.exit(1);
'''.replace('SCRIPT', scripts[0])
            result = subprocess.run([node, '-e', harness], capture_output=True, timeout=10, check=False)
            assert result.returncode == 0
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_restore_javascript_failure_is_classified_without_exception_text(monkeypatch, caplog):
    client, parent = _make(monkeypatch, '/_uc58_scroll_exception')
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda _: True))
            def fail(*_args, **_kwargs):
                raise RuntimeError('private synthetic error')
            monkeypatch.setattr(client, 'run_javascript', fail)
            view._restore_scroll([20])
            assert 'stage=restore type=RuntimeError' in caplog.text
            assert 'private synthetic error' not in caplog.text
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_viewer_close_runs_real_capture_and_restore(monkeypatch):
    client, parent = _make(monkeypatch, '/_uc58_real_scroll_resume')
    scripts = []
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            await view.open()
            view.load_more()
            monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda _: True))
            def javascript(code, **kwargs):
                scripts.append(code)
                if 'timeout' in kwargs:
                    async def result():
                        return [125.5]
                    return result()
                return None
            monkeypatch.setattr(client, 'run_javascript', javascript)
            await view.open_work('101')
            view.hide()
            view.viewer.close_viewer()
            await _settle(view)
            assert view.opened and view.dialog.value and view.shown == 100
            assert any('return n ? [n.scrollTop]' in code for code in scripts)
            assert any('const tops=[125.5]' in code for code in scripts)
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_viewer_close_explicitly_restores_zero_scroll_and_preserves_grid_and_shown(monkeypatch):
    node = shutil.which('node')
    assert node is not None
    client, parent = _make(monkeypatch, '/_uc09_zero_scroll_resume')
    scripts = []
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            await view.open()
            view.load_more()
            assert view.mode == 'grid' and view.shown == 100
            monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda _: True))
            def javascript(code, **kwargs):
                scripts.append(code)
                if 'timeout' in kwargs:
                    async def result():
                        return [0]
                    return result()
                return None
            monkeypatch.setattr(client, 'run_javascript', javascript)
            await view._open_grid_card(SimpleNamespace(
                args=dict(epoch=view.grid.render_epoch, action='open', work_id='101')))
            assert not view.dialog.value
            view.hide()
            view.viewer.close_viewer()
            await _settle(view)
            assert view.opened and view.dialog.value
            assert view.shown == 100 and view.mode == 'grid' and view.grid.visible
            restore_scripts = [code for code in scripts if 'const tops=[0]' in code]
            assert any('return n ? [n.scrollTop]' in code for code in scripts)
            assert len(restore_scripts) == 1
            assert 'parentElement' not in restore_scripts[0]
            harness = r'''
let now=0, queue=[], background={scrollTop:321}, top=0, drifted=false;
const element={isConnected:true,clientHeight:837,parentElement:background,
  get scrollHeight(){return 915},get scrollTop(){
    if(!drifted && now>=80){drifted=true;top=78;}
    return top;
  },
  set scrollTop(v){top=Math.max(0,Math.min(v,this.scrollHeight-this.clientHeight));}};
const document={getElementById:()=>element};
const performance={now:()=>now};
const requestAnimationFrame=(fn)=>queue.push([16,fn]);
const setTimeout=(fn,delay)=>queue.push([delay,fn]);
SCRIPT
while(queue.length){let [delay,fn]=queue.shift();now+=delay;fn();if(now>3000)break;}
if(!drifted || top!==0 || background.scrollTop!==321)process.exit(1);
'''.replace('SCRIPT', restore_scripts[0])
            result = subprocess.run([node, '-e', harness], capture_output=True, timeout=10, check=False)
            assert result.returncode == 0
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_restore_scroll_accepts_zero_and_rejects_false_and_empty(monkeypatch):
    client, parent = _make(monkeypatch, '/_uc09_zero_validation')
    scripts = []
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda _: True))
            monkeypatch.setattr(client, 'run_javascript', lambda code, **_: scripts.append(code))
            for invalid in ([], [False]):
                view._restore_scroll(invalid)
            assert not scripts
            view._restore_scroll([0])
            view._restore_scroll([0.0])
            assert len(scripts) == 2
            assert 'const tops=[0]' in scripts[0]
            assert 'const tops=[0.0]' in scripts[1]
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_resume_restores_captured_layout_mode_and_shown(monkeypatch):
    client, parent = _make(monkeypatch, '/_uc09_mode_resume')
    scripts = []
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            await view.open()
            view.load_more()
            monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda _: True))
            def javascript(code, **kwargs):
                scripts.append(code)
                if 'timeout' in kwargs:
                    async def result():
                        return [0]
                    return result()
                return None
            monkeypatch.setattr(client, 'run_javascript', javascript)
            await view.open_work('101')
            view.hide()
            view.mode = 'list'
            view._sync_layout_button()
            view.viewer.close_viewer()
            await _settle(view)
            assert view.opened and view.dialog.value
            assert view.shown == 100 and view.mode == 'grid' and view.grid.visible
            assert view.layout_button.props['aria-label'] == '一覧表示'
            assert any('const tops=[0]' in code for code in scripts)
            view.close()
    finally:
        client.delete()
