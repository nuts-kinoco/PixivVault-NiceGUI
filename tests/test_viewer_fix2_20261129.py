from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons

from test_original_author_follow import action_stack
from z_learning_support_20261118 import open_discovery_view


@pytest.mark.parametrize('invalidate', ['disable', 'close', 'account'])
async def test_learning_bookmark_invalidated_during_verification(tmp_path, monkeypatch, invalidate):
    started = asyncio.Event()
    proceed = asyncio.Event()
    sent = []

    async def verify_account(*, cancelled):
        started.set()
        await proceed.wait()
        return '7'

    async def execute(intent, *, cancelled, **kwargs):
        if cancelled():
            return NS(status='cancelled', remote_state=None)
        sent.append(intent.action)
        return NS(status='confirmed', remote_state=True)

    view, services, _, cleanup = await open_discovery_view(
        tmp_path, monkeypatch, route='/_fix2_learning_bookmark')
    actions = NS(cached_verified_account_id=None, verify_account=verify_account, execute=execute)
    services.pixiv_actions = actions
    try:
        view._on_loaded(NS(args=view._image_url))
        task = asyncio.create_task(view._bookmark_current(dict(
            work_id=view.state.current_artwork.work_id, generation=view.state.generation)))
        await asyncio.wait_for(started.wait(), 2)
        actions.cached_verified_account_id = '9' if invalidate == 'account' else '7'
        if invalidate == 'disable':
            services.pixiv_actions = None
        elif invalidate == 'close':
            view.close()
        proceed.set()
        assert await task is False
        assert sent == []
    finally:
        proceed.set()
        await cleanup()


def test_only_shared_ui_action_request_can_call_pixiv_execute():
    root = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui'
    # The other execute attributes in the UI belong to local quarantine,
    # learning reset and migration. Restrict the exception to their receivers.
    raw_calls = []
    for path in (root / 'ui').rglob('*.py'):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        raw_calls.extend((path.name, ast.unparse(node.value)) for node in ast.walk(tree)
                         if isinstance(node, ast.Attribute) and node.attr == 'execute')
    assert sorted(raw_calls) == sorted([
        ('duplicate_view.py', 'self.source'), ('duplicate_view.py', 'self.source'),
        ('learning_reset.py', 'self'), ('stop_migration_view.py', 'self'),
        ('stop_migration_view.py', 'self.service'),
        ('pixiv_action_request.py', 'self.actions'),
    ])


@pytest.mark.parametrize('invalidate', ['disable', 're-enable', 'close'])
async def test_follow_guard_runs_at_actual_pre_post_checkpoint(action_stack, monkeypatch, invalidate):
    stack = action_stack
    services = NS(pixiv_actions=stack.actions, pixiv_actions_revision=1, live_client=stack.reader)
    reached_dispatch = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    mark_dispatch = stack.actions._mark_dispatch

    def wait_at_dispatch(control):
        loop.call_soon_threadsafe(reached_dispatch.set)
        assert release.wait(5)
        return mark_dispatch(control)

    monkeypatch.setattr(stack.actions, '_mark_dispatch', wait_at_dispatch)
    client = Client(ui.page('/_fix2_before_post'))
    task = None
    try:
        with client:
            button = PixivActionButtons(services)
            button.bind('11', '91')
            task = asyncio.create_task(button.click('follow', button.follow.props['data-action-token']))
            await asyncio.wait_for(reached_dispatch.wait(), 3)
            if invalidate == 'close':
                button.close()
            else:
                services.pixiv_actions = None
                services.pixiv_actions_revision += 1
                if invalidate == 're-enable':
                    services.pixiv_actions = stack.actions
                    services.pixiv_actions_revision += 1
            release.set()
            assert await task is False
            assert stack.http.posts == []
    finally:
        release.set()
        if task is not None:
            await task
        client.delete()
