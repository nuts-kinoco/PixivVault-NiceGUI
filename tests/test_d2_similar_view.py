"""D2 reuses the shared card grid and keeps filter controls stable."""

from types import SimpleNamespace
import asyncio

from nicegui import Client, ui

from pixivvault_nicegui.ui.card_grid import CardGrid
from pixivvault_nicegui.ui.similar_view import SimilarView


def test_similar_dialog_has_shared_grid_and_filter_controls():
    client = Client(ui.page('/_d2_similar_controls'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *_: None)
            assert isinstance(view.results, CardGrid)
            assert view.filter_include.label == '含むタグ'
            assert view.filter_exclude.label == '除外タグ'
            assert view.filter_unread.text == '未読のみ（閲覧済み除外）'
            assert view.filter_ai.text == 'AIタグも検索に含める'
    finally:
        client.delete()


def test_similar_dialog_publishes_page_cards_from_verified_search():
    class Search:
        def available_tags(self):
            return ['blue']
        def search(self, work, page, filters, **kwargs):
            assert (work, page) == ('1', 1)
            assert not filters.include
            return {'status': 'ok', 'pool_size': 2, 'omitted_unverified': 1,
                    'results': [(('2', 2), .8)]}

    client = Client(ui.page('/_d2_similar_results'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *_: None, verified_search=Search())
            asyncio.run(view.show('1', 'Example', 1))
            assert len(view.results.props['cards']) == 1
            card = view.results.props['cards'][0]
            assert (card['artwork_id'], card['page_no'], card['work_id']) == ('2', 1, '2/2')
            assert view._result_pages[card['work_id']] == ('2', 2)
            view.close()
    finally:
        client.delete()


def test_similar_dialog_applies_filters_and_rejects_unverified_click():
    calls = []
    opened = []
    class Search:
        def available_tags(self):
            return ['blue']
        def search(self, work, page, filters, **kwargs):
            calls.append(filters)
            return {'status': 'ok', 'pool_size': 2, 'results': [(('2', 1), .8)]}
        def page_available(self, work, page):
            return False
    client = Client(ui.page('/_d2_similar_filtering'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *args: opened.append(args), verified_search=Search())
            async def exercise():
                await view.show('1', 'Example', 1)
                view.filter_include.set_value(['blue'])
                view.filter_unread.set_value(True)
                await view._filter_changed(None)
                assert calls[-1].include == {'blue'}
                assert calls[-1].unread_only
                await view.select('2', 1, generation=view.generation)
                assert opened == []
                view.close()
            asyncio.run(exercise())
    finally:
        client.delete()


def test_similar_filter_tag_moves_to_latest_side_instead_of_failing():
    calls = []
    class Search:
        def available_tags(self):
            return ['blue', 'red']
        def search(self, work, page, filters, **kwargs):
            calls.append(filters)
            return {'status': 'ok', 'pool_size': 2, 'results': []}
    client = Client(ui.page('/_d2_similar_filter_conflict'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *_: None, verified_search=Search())
            def choose(select, value):
                view._setting_filters = True
                try:
                    select.set_value(value)
                finally:
                    view._setting_filters = False
                return SimpleNamespace(sender=select, value=value)
            async def exercise():
                await view.show('1', 'Example', 1)
                await view._filter_changed(choose(view.filter_include, ['blue', 'red']))
                assert calls[-1].include == {'blue', 'red'}
                # Same tag (different case) chosen as an exclusion: it leaves the include side.
                await view._filter_changed(choose(view.filter_exclude, ['Blue']))
                assert view.filter_include.value == ['red']
                assert calls[-1].include == {'red'} and calls[-1].exclude == {'blue'}
                assert view.notice.text == '条件に合う保存作品がありません'
                assert view.clear_filters.visible
                # And back again: choosing it as an include removes the exclusion.
                await view._filter_changed(choose(view.filter_include, ['red', 'blue']))
                assert view.filter_exclude.value == []
                assert calls[-1].include == {'red', 'blue'} and not calls[-1].exclude
                view.close()
            asyncio.run(exercise())
    finally:
        client.delete()


def test_unverified_reference_never_offers_analysis():
    class Search:
        def available_tags(self):
            return []
        def search(self, *_args, **_kwargs):
            return {'status': 'no_query_embedding', 'pool_size': 0, 'results': [],
                    'query_verified': False}
    client = Client(ui.page('/_d2_unverified_reference'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *_: None,
                               verified_search=Search(), analyze=lambda *_args, **_kwargs: None)
            async def exercise():
                await view.show('1', 'Example', 1)
                assert not view.analyze_button.visible
                assert not view._analysis_available
                view.close()
            asyncio.run(exercise())
    finally:
        client.delete()


def test_similar_ai_filter_uses_derived_tags_only_when_enabled():
    calls = []
    class Search:
        def available_tags(self, *, include_ai=False):
            return {'sky': 'sky（AI予測）'} if include_ai else []
        def search(self, _work, _page, _filters, **kwargs):
            calls.append(kwargs.get('include_ai', False))
            return {'status': 'ok', 'pool_size': 1, 'results': []}
    client = Client(ui.page('/_d2_similar_ai'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *_: None, verified_search=Search())
            async def exercise():
                await view.show('1', 'Example', 1)
                assert not calls[-1]
                view.filter_ai.set_value(True)
                await view._filter_changed(None)
                assert calls[-1] is True
                assert view.filter_include.options == {'sky': 'sky（AI予測）'}
                view.close()
            asyncio.run(exercise())
    finally:
        client.delete()


def test_similar_view_cancels_previous_search_when_superseded():
    import threading
    from pixivvault_nicegui.similar_saved import SearchCancelled

    started = threading.Event()
    cancelled_seen = threading.Event()

    class SlowSearch:
        def available_tags(self):
            return []

        def search(self, work, page, _filters, *, cancelled=None, **_kwargs):
            if work == '1':
                started.set()
                while not (cancelled is not None and cancelled()):
                    threading.Event().wait(0.005)
                cancelled_seen.set()
                raise SearchCancelled()
            return {'status': 'ok', 'pool_size': 2, 'omitted_unverified': 0,
                    'results': [(('9', 1), .9)]}

    client = Client(ui.page('/_d2_similar_cancel'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *_: None, verified_search=SlowSearch())

            async def exercise():
                first = asyncio.create_task(view.show('1', 'Old', 1))
                while not started.is_set():
                    await asyncio.sleep(0.005)
                await view.show('2', 'New', 1)
                await first
                assert cancelled_seen.is_set()
                assert not view.retry.visible
                assert [card['artwork_id'] for card in view.results.props['cards']] == ['9']
                view.close()

            asyncio.run(exercise())
    finally:
        client.delete()


def test_one_filter_choice_runs_one_search_through_real_event_dispatch(monkeypatch):
    """NiceGUI dispatches the other side's programmatic change later (Dots review 12-23)."""
    from nicegui import core
    calls = []
    class Search:
        def available_tags(self, **_):
            return ['ｂｌｕｅ', 'Blue', 'ＢＬＵＥ', 'red']
        def search(self, work, page, filters, **kwargs):
            calls.append((sorted(filters.include), sorted(filters.exclude)))
            return {'status': 'ok', 'pool_size': 2, 'results': []}
    client = Client(ui.page('/_d2_similar_real_dispatch'))
    try:
        with client:
            view = SimilarView(SimpleNamespace(), lambda *_: None, verified_search=Search())
            async def idle():
                # Allow event dispatch and wait for the actual search worker, not for
                # an arbitrary number of loop ticks while a worker thread is starting.
                await asyncio.sleep(0)
                await asyncio.wait_for(view._wait_for_search(view._search_task), timeout=2)
            async def exercise():
                monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
                await view.show('1', 'Example', 1)
                view.filter_include.set_value(['ｂｌｕｅ', 'red']); await idle()
                calls.clear()
                view.filter_exclude.set_value(['Blue']); await idle()
                assert calls == [(['red'], ['blue'])]
                assert view.filter_include.value == ['red']
                calls.clear()
                view.filter_include.set_value(['red', 'ＢＬＵＥ']); await idle()
                assert calls == [(['blue', 'red'], [])]
                assert view.filter_exclude.value == []
                view.close()
            asyncio.run(exercise())
    finally:
        client.delete()
