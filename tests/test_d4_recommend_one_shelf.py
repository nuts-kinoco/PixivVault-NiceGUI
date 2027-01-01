from types import SimpleNamespace
from dataclasses import dataclass
import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.recommendation_media import RecommendationMediaSnapshot, RecommendationVisual
from pixivvault_nicegui.library_media_registry import PinnedLibraryImages
from pixivvault_nicegui.saved_media_guard import (CORRUPT, PENDING, VERIFIED, MediaVerificationState,
                                                 require_media_ready)
from pixivvault_nicegui.visual_preference_store import VisualPreferenceStore
from pixivvault_nicegui.visual_preference_worker import VisualPreferenceWorker
from pixivvault_nicegui.ui.card_grid import CardGrid
from pixivvault_nicegui.ui.recommend_view import RecommendView
from test_x_ctx_ranking_20261118 import FakeActions


@dataclass(frozen=True)
class Frame:
    work_id: str
    title: str
    author_id: str = ''
    author_name: str = ''
    tags: tuple = ()
    deleted: bool = False
    unavailable: bool = False


def test_superlike_shelf_uses_shared_grid_for_anonymous_frames():
    # No artwork, image or real identifier: these are text-only frame values.
    slots = tuple(Frame(work_id=f'slot-{i}', title=f'Frame {i}')
                  for i in range(289))
    group = SimpleNamespace(key='frames', title='Frames', works=slots)
    services = ApplicationServices(1)
    client = Client(ui.page('/_d4_one_shelf'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view._render_generation = 1
                view.data = dict(order=('superlike',), sections={'superlike': (group,)},
                                 writable=True, can_acquire=False, unavailable=(), collapsed=(),
                                 boosted=(), errors={})
                view.visible[('superlike', 'frames')] = len(slots)
                with view.body:
                    view._shelf_boxes['superlike'] = ui.column()
                view._render_shelf('superlike', {})
                grids = [element for element in view._shelf_boxes['superlike'].descendants()
                         if isinstance(element, CardGrid)]
                assert len(grids) == 1
                assert [card['work_id'] for card in grids[0].props['cards']] == [slot.work_id for slot in slots]
                assert len(list(view._shelf_boxes['superlike'].descendants())) < 100
                grid = grids[0]
                binding = view._action_bindings['superlike'][0]
                card = grid.props['cards'][0]
                args = dict(action='menu-open', epoch=grid.render_epoch, card_key=card['key'],
                            work_id=card['work_id'], value=1)
                binding.handle(SimpleNamespace(args=args))
                assert grid.props['recommend_menu_state']['work_id'] == 'slot-0'
                assert not grid.props['recommend_menu_state']['bookmark']['enabled']
                binding.handle(SimpleNamespace(args=dict(args, action='menu-close')))
                assert not binding.sessions
                binding.handle(SimpleNamespace(args=dict(args, action='menu-open')))
                assert not binding.sessions  # A delayed event cannot reopen the retired session.
            finally:
                view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_shared_pixiv_actions_reject_old_card_and_keep_target(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    hub = SimpleNamespace(add=lambda _: None, remove=lambda _: None, refresh=lambda: None)
    monkeypatch.setattr('pixivvault_nicegui.ui.pixiv_action_buttons._client_hub', lambda *_: hub)
    slots = (Frame('1001', 'A', author_id='91'), Frame('1002', 'B', author_id='92'))
    group = SimpleNamespace(key='frames', title='Frames', works=slots)
    services = ApplicationServices(1)
    services.pixiv_actions = FakeActions(False)
    client = Client(ui.page('/_d4_shelf_actions'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view._render_generation = 1
                view.data = dict(order=('superlike',), sections={'superlike': (group,)},
                                 writable=True, can_acquire=False, unavailable=(), collapsed=(),
                                 boosted=(), errors={})
                with view.body:
                    view._shelf_boxes['superlike'] = ui.column()
                view._render_shelf('superlike', {})
                binding = view._action_bindings['superlike'][0]
                grid = binding.grid
                first, second = grid.props['cards']

                def event(card, action, value):
                    binding.handle(SimpleNamespace(args=dict(action=action, epoch=grid.render_epoch,
                        card_key=card['key'], work_id=card['work_id'], value=value)))

                event(first, 'menu-open', 1)
                old_token = grid.props['recommend_menu_state']['bookmark']['token']
                event(second, 'menu-open', 2)
                new_token = grid.props['recommend_menu_state']['bookmark']['token']
                assert old_token and new_token and old_token != new_token
                event(first, 'bookmark', dict(sequence=1, token=old_token))
                await asyncio.sleep(0)
                assert not services.pixiv_actions.intents
                event(second, 'bookmark', dict(sequence=2, token=old_token))
                await asyncio.sleep(0)
                assert not services.pixiv_actions.intents
                # Open again after the refused action and use its exact token.
                event(second, 'menu-open', 3)
                token = grid.props['recommend_menu_state']['bookmark']['token']
                event(second, 'bookmark', dict(sequence=3, token=token))
                for _ in range(5):
                    await asyncio.sleep(0)
                assert [(intent.action, intent.target_id, intent.author_id)
                        for intent in services.pixiv_actions.intents] == [('bookmark_add', '1002', '92')]
            finally:
                view.close()
    finally:
        client.delete()


def test_unverified_visual_replacement_never_exposes_base_image_as_other_frame():
    base, replacement = Frame('slot-base', 'Base'), Frame('slot-other', 'Other')
    group = SimpleNamespace(key='frames', title='Frames', works=(base,))
    media = SimpleNamespace(thumbnail_url=lambda _: '/media/anonymous',
                            saved_display_current=lambda _: False, close=lambda: None)
    services = ApplicationServices(1)
    client = Client(ui.page('/_d4_shelf_unverified'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view._render_generation = 1
                view.data = dict(order=('superlike',), sections={'superlike': (group,)},
                                 writable=False, can_acquire=False, unavailable=(), collapsed=(),
                                 boosted=(), errors={})
                view._media = media
                with view.body:
                    view._shelf_boxes['superlike'] = ui.column()
                unit = (SimpleNamespace(work=replacement, image=None),)
                view._render_shelf('superlike', {('superlike', 'frames', group.works): unit})
                card = view._action_bindings['superlike'][0].grid.props['cards'][0]
                assert card['work_id'] == 'slot-other'
                assert card['src'] == '/media/anonymous'
                assert card['hide_original'] is True
                assert card['visual_src'] is None
            finally:
                view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_reason_action_keeps_its_card_guard_during_busy_state(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    slot = Frame('1001', 'A', author_id='91')
    group = SimpleNamespace(key='frames', title='Frames', works=(slot,))
    services = ApplicationServices(1)
    client = Client(ui.page('/_d4_shelf_reason'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view._render_generation = 1
                view.data = dict(order=('superlike',), sections={'superlike': (group,)},
                                 writable=True, can_acquire=False, unavailable=(), collapsed=(),
                                 boosted=(), errors={})
                with view.body:
                    view._shelf_boxes['superlike'] = ui.column()
                view._render_shelf('superlike', {})
                binding = view._action_bindings['superlike'][0]
                grid = binding.grid
                card = grid.props['cards'][0]
                args = dict(epoch=grid.render_epoch, card_key=card['key'], work_id=card['work_id'])
                binding.handle(SimpleNamespace(args=dict(args, action='menu-open', value=1)))
                binding.handle(SimpleNamespace(args=dict(args, action='hide-reason',
                    value=dict(sequence=1, origin=f'{grid.html_id}-recommend-origin-1'))))
                for _ in range(3):
                    await asyncio.sleep(0)
                calls = []
                async def hide(kind, target, hidden, *, reason, is_current):
                    view.busy = True
                    calls.append((kind, target, reason, is_current()))
                    view.busy = False
                monkeypatch.setattr(view, 'hide', hide)
                await view.choose_hide_reason('style')
                assert calls == [('work', '1001', 'style', True)]
            finally:
                view.close()
    finally:
        client.delete()


def test_rendered_anonymous_shelf_records_actual_exposure_order():
    slots = (Frame('slot-a', 'A'), Frame('slot-b', 'B'))
    group = SimpleNamespace(key='frames', title='Frames', works=slots)
    events = []
    store = SimpleNamespace(_event_purge=object(), _check_paths=lambda: None,
                            _read_epoch=lambda *_args, **_kwargs: 17)
    observer = SimpleNamespace(store=store, exposure_token=lambda: 'generation-token',
                               enqueue_exposure=lambda payload, epoch, token: events.append((payload, epoch, token)))
    visual = RecommendationVisual(observer, enabled=lambda: False)
    services = ApplicationServices(1)
    services.recommendation_visual = visual
    client = Client(ui.page('/_d4_shelf_exposure'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view.data = dict(order=('superlike',), sections={'superlike': (group,)}, writable=True,
                                 can_acquire=False, unavailable=(), collapsed=(), boosted=(), errors={})
                view.render(preserve_viewer=True)
                grid = view._action_bindings['superlike'][0].grid
                assert [card['work_id'] for card in grid.props['cards']] == ['slot-a', 'slot-b']
                assert len(events) == 1
                payload, epoch, token = events[0]
                assert (epoch, token) == (17, 'generation-token')
                assert [(row['work_id'], row['section'], row['group'], row['base_rank'], row['rank'],
                         row['image_available']) for row in payload['candidates']] == [
                    ('slot-a', 'superlike', 'frames', 1, 1, False),
                    ('slot-b', 'superlike', 'frames', 2, 2, False)]
            finally:
                view.close()
    finally:
        client.delete()


def test_rendered_shelf_exposure_reaches_isolated_durable_store(tmp_path):
    slots = (Frame('1001', 'A'), Frame('1002', 'B'))
    group = SimpleNamespace(key='frames', title='Frames', works=slots)
    store = VisualPreferenceStore(tmp_path / 'visual', profile='test-profile',
                                  account='test-account', protected_paths=())
    worker = VisualPreferenceWorker(store, None)
    services = ApplicationServices(1)
    services.recommendation_visual = RecommendationVisual(worker, enabled=lambda: False)
    client = Client(ui.page('/_d4_durable_shelf_exposure'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view.data = dict(order=('superlike',), sections={'superlike': (group,)}, writable=True,
                                 can_acquire=False, unavailable=(), collapsed=(), boosted=(), errors={})
                view.render(preserve_viewer=True)
                worker.flush_events()
                event, = store.events()
                assert event.kind == 'recommendation_exposure'
                rows = event.payload['candidates']
                assert [(row['work_id'], row['section'], row['group'], row['base_rank'], row['rank'],
                         row['image_available']) for row in rows] == [
                    ('1001', 'superlike', 'frames', 1, 1, False),
                    ('1002', 'superlike', 'frames', 2, 2, False)]
            finally:
                view.close()
    finally:
        worker.retire()
        worker.flush_events()
        client.delete()


def test_saved_frame_grid_respects_verification_generation_without_image_bytes():
    slot = Frame('slot-saved', 'Saved frame')
    group = SimpleNamespace(key='frames', title='Frames', works=(slot,))
    verification = MediaVerificationState()
    owner = SimpleNamespace(_media_verification=verification)

    class Registry:
        def can_open(self, _token, work_id):
            try:
                require_media_ready(owner, 'image', work_id, generation='generation-1')
                return True
            except (ValueError, RuntimeError):
                return False

        def recommendation_thumbnail_url(self, _token, _work_id):
            return '/media/verified-anonymous-frame'

        def release_pin(self, pin):
            pin.closed = True

    pin = PinnedLibraryImages(Registry(), 'anonymous-snapshot')
    media = RecommendationMediaSnapshot.__new__(RecommendationMediaSnapshot)
    media.closed = False
    media.works = {slot.work_id: slot}
    media.saved = {slot.work_id: object()}
    media.reserved = frozenset((slot.work_id,))
    media.blocked = frozenset()
    media.local_pin, media.remote_pin = pin, None
    media.services = SimpleNamespace()
    services = ApplicationServices(1)
    client = Client(ui.page('/_d4_saved_frame_gate'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view.data = dict(order=('superlike',), sections={'superlike': (group,)}, writable=False,
                                 can_acquire=False, unavailable=(), collapsed=(), boosted=(), errors={})
                view._media = media
                with view.body:
                    view._shelf_boxes['superlike'] = ui.column()

                def draw():
                    view._render_generation += 1
                    view._shelf_boxes['superlike'].clear()
                    view._render_shelf('superlike', {})
                    return view._action_bindings['superlike'][0].grid.props['cards'][0]['src']

                verification.mark('image', slot.work_id, PENDING, generation='generation-1')
                assert draw() is None
                verification.finish_pending('image', slot.work_id, 'generation-1', VERIFIED)
                assert draw() == '/media/verified-anonymous-frame'
                verification.mark('image', slot.work_id, VERIFIED, generation='generation-2')
                assert draw() is None
                verification.mark('image', slot.work_id, CORRUPT, generation='generation-1')
                assert draw() is None
            finally:
                view.close()
    finally:
        client.delete()

@pytest.mark.parametrize('kind', ['certain', 'trend_added', 'boosted'])
def test_grouped_shelves_use_shared_grid_without_changing_order(kind):
    groups = tuple(SimpleNamespace(key=f'group-{n}', title=f'Group {n}',
                  works=tuple(Frame(f'slot-{n}-{i}', f'Frame {n}-{i}') for i in range(3)),
                  exhausted=True) for n in range(2))
    services = ApplicationServices(1)
    client = Client(ui.page('/_d4_groups_' + kind))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                view._render_generation = 1
                view.data = dict(order=(kind,), sections={kind: groups}, writable=True,
                                 can_acquire=False, unavailable=(), collapsed=(),
                                 certain_group_collapsed=(), added_tags=(), boosted=(), errors={})
                with view.body:
                    view._shelf_boxes[kind] = ui.column()
                view._render_shelf(kind, {})
                bindings = view._action_bindings[kind]
                assert len(bindings) == len(groups)
                for binding, group in zip(bindings, groups):
                    assert [row['work_id'] for row in binding.grid.props['cards']] == [w.work_id for w in group.works]
                    assert binding.work_ids == tuple(w.work_id for w in group.works)
                if kind == 'certain':
                    assert set(view._certain_buttons) == {g.key for g in groups}
            finally:
                view.close()
    finally:
        client.delete()
