"""Reproducing tests for E04-D second-change redraws during background local tag scans (2026-12-30)."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
from copy import deepcopy
from types import MappingProxyType
from unittest.mock import Mock

import pytest

from pixivvault_nicegui.local_tag_view import LocalTagSnapshot
from pixivvault_nicegui.ui import learning_view as learning_view_mod
from z_learning_support_20261118 import open_discovery_view, settled


class _FakeLocalTagView:
    def __init__(self):
        self._epoch = 0
        self._fingerprint = None
        self._seed_counts = MappingProxyType({})

    def advance(self, fp='fp-1', seed_counts=None):
        self._epoch += 1
        self._fingerprint = fp
        if seed_counts is not None:
            self._seed_counts = MappingProxyType(seed_counts)

    def revision(self):
        return self._epoch, self._fingerprint

    def snapshot(self):
        return LocalTagSnapshot(self._epoch, self._fingerprint, MappingProxyType({}), self._seed_counts)

    def merge_preferences(self, base, snapshot):
        result = deepcopy(base)
        if snapshot is None or snapshot.epoch != self._epoch or snapshot.fingerprint is None:
            return result
        for tag, (display, amount) in snapshot.seed_counts.items():
            counts = result.setdefault(tag, {'display_tag': display})
            counts['seed_saved'] = counts.get('seed_saved', 0) + amount
        return result

    def close(self):
        pass


@pytest.mark.asyncio
async def test_render_trend_skips_dom_clear_when_content_unchanged(tmp_path, monkeypatch):
    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=5)
    try:
        rows = (
            {'tag': 'cat', 'display': 'cat', 'score': 0.9, 'like_count': 8, 'shown_count': 10, 'at_cap': False},
            {'tag': 'sky', 'display': 'sky', 'score': 0.6, 'like_count': 5, 'shown_count': 10, 'at_cap': False},
        )
        trend_ready = {'judged': 20, 'ready': True, 'rows': rows, 'local_seed_rows': (), 'local_revision': None}
        with view.client:
            view._trend_rail_rows = 6
            view._render_trend(trend_ready)
            first_children = tuple(view.trend_content.default_slot.children)
            assert first_children
            clear_spy = Mock(wraps=view.trend_content.clear)
            monkeypatch.setattr(view.trend_content, 'clear', clear_spy)

            # Identical trend & layout must not clear/rebuild the trend panel DOM.
            view._render_trend(dict(trend_ready))
            clear_spy.assert_not_called()
            assert tuple(view.trend_content.default_slot.children) == first_children

            # Changing any displayed field must redraw immediately.
            updated_rows = (
                {'tag': 'cat', 'display': 'cat', 'score': 0.9, 'like_count': 9, 'shown_count': 11, 'at_cap': False},
                rows[1],
            )
            view._render_trend(dict(trend_ready, judged=21, rows=updated_rows))
            assert clear_spy.call_count == 1
            texts = [getattr(item, 'text', None) for item in view.trend_content.descendants()]
            assert 'いいね9・表示11' in texts

            # Seed mode (ready=False) also skips identical redraws and updates when rows change.
            seed_trend = {
                'judged': 3, 'ready': False, 'rows': (),
                'local_seed_rows': ({'tag': 'cat', 'display': 'cat', 'count': 4},),
                'local_revision': None,
            }
            view._render_trend(seed_trend)
            assert clear_spy.call_count == 2
            view._render_trend(dict(seed_trend))
            assert clear_spy.call_count == 2
            view._render_trend(dict(
                seed_trend,
                local_seed_rows=({'tag': 'cat', 'display': 'cat', 'count': 5},),
            ))
            assert clear_spy.call_count == 3
            seed_texts = [getattr(item, 'text', None) for item in view.trend_content.descendants()]
            assert '保存 5 件' in seed_texts
    finally:
        await cleanup()


@pytest.mark.asyncio
async def test_watch_local_seeds_skips_redundant_redraw_while_background_running(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=5)
    try:
        fake_local = _FakeLocalTagView()
        monkeypatch.setattr(service, 'local_tag_view', fake_local, raising=False)

        with view.client:
            initial_trend = await service.trend_snapshot()
            view._render_trend(initial_trend)
            view._local_trend_revision = fake_local.revision()

        clear_spy = Mock(wraps=view.trend_content.clear)
        monkeypatch.setattr(view.trend_content, 'clear', clear_spy)
        snapshot_calls = 0
        orig_snapshot = service.trend_snapshot

        async def counted_snapshot():
            nonlocal snapshot_calls
            snapshot_calls += 1
            return await orig_snapshot()

        monkeypatch.setattr(service, 'trend_snapshot', counted_snapshot)
        rerank_spy = Mock()
        monkeypatch.setattr(view, 'refresh_tagger_order', rerank_spy)

        # Shorten the 3.0s poll timeout inside _watch_local_seeds for fast deterministic testing.
        real_wait_for = asyncio.wait_for

        async def fast_wait_for(aw, timeout):
            return await real_wait_for(aw, timeout=0.03 if timeout == 3.0 else timeout)

        monkeypatch.setattr(learning_view_mod.asyncio, 'wait_for', fast_wait_for)

        pending = Future()
        with view.client:
            task = asyncio.create_task(view._watch_local_seeds(pending))
            # While active and revision unchanged: multiple timeout cycles must not clear DOM or query DB.
            await asyncio.sleep(0.12)
            assert snapshot_calls == 0
            assert clear_spy.call_count == 0

            # While inactive: even if revision bumps, hidden view must not churn trend DOM.
            view.set_active(False)
            fake_local.advance('fp-1', {'cat': ('cat', 3)})
            await asyncio.sleep(0.10)
            assert snapshot_calls == 0
            assert clear_spy.call_count == 0

            # When background scan finishes, completion updates trend and triggers rerank once.
            pending.set_result(None)
            await asyncio.wait_for(task, timeout=2.0)
            assert snapshot_calls == 1
            rerank_spy.assert_called_once()
    finally:
        await cleanup()


@pytest.mark.asyncio
async def test_reload_storage_initializes_local_trend_revision_to_avoid_duplicate_refresh(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=5)
    try:
        fake_local = _FakeLocalTagView()
        monkeypatch.setattr(service, 'local_tag_view', fake_local, raising=False)
        monkeypatch.setattr(service, '_seed_executor', object(), raising=False)
        monkeypatch.setattr(service, 'refresh_saved_seeds', lambda: None, raising=False)

        refresh_calls = 0
        orig_refresh_local = view._refresh_local_trend

        async def counted_refresh_local():
            nonlocal refresh_calls
            refresh_calls += 1
            return await orig_refresh_local()

        monkeypatch.setattr(view, '_refresh_local_trend', counted_refresh_local)
        rerank_spy = Mock()
        monkeypatch.setattr(view, 'refresh_tagger_order', rerank_spy)

        # Speed up _watch_local_revision sleep from 0.5s to 0.02s for test determinism.
        real_sleep = asyncio.sleep

        async def fast_sleep(delay, *args, **kwargs):
            return await real_sleep(0.02 if delay == 0.5 else delay, *args, **kwargs)

        monkeypatch.setattr(learning_view_mod.asyncio, 'sleep', fast_sleep)

        with view.client:
            view._local_trend_revision = None
            if view._local_revision_task is not None:
                view._local_revision_task.cancel()
                view._local_revision_task = None
            view.reload_storage()
        await settled(view)
        await real_sleep(0.10)

        # No spurious refresh when local.revision() has not changed since reload_storage.
        assert view._local_trend_revision == (0, None)
        assert refresh_calls == 0
        rerank_spy.assert_not_called()

        # Once local.revision() actually advances, _watch_local_revision refreshes and reranks.
        fake_local.advance('fp-1', {'cat': ('cat', 3)})
        deadline = asyncio.get_running_loop().time() + 2.0
        while refresh_calls == 0 and asyncio.get_running_loop().time() < deadline:
            await real_sleep(0.02)
        assert refresh_calls == 1
        assert view._local_trend_revision == (1, 'fp-1')
        rerank_spy.assert_called_once()
    finally:
        await cleanup()
