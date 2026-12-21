from types import SimpleNamespace
from dataclasses import dataclass
import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.services import ApplicationServices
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
