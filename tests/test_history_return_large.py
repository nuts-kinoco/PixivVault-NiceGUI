import cProfile
import asyncio
import io
import json
import os
import pstats
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from test_history_visible_return import settled


def test_history_snapshot_reuses_immutable_author_aggregation():
    from dataclasses import replace

    works = tuple(LibraryWork(Artwork(str(i), str(i), 'Author'), str(i)) for i in range(3))
    before = LibrarySnapshot(works)
    authors = before.authors
    assert before.authors is authors
    changed = replace(works[0], view_count=1, artwork=replace(works[0].artwork, viewed=True))
    after = before.with_history_updates({'0': changed})
    assert after.authors is after.authors
    assert after.authors[0].view_count == 1
    assert before.authors[0].view_count == 0
    assert after.authors[1].works[0] is works[1]


@pytest.mark.asyncio
async def test_large_library_open_return_reopen_and_clear(tmp_path):
    services = ApplicationServices(1, learning_sandbox=tmp_path)
    art = services.artworks[0]
    services.library = LibrarySnapshot((LibraryWork(art, 'saved-author'),) + tuple(
        LibraryWork(Artwork(str(800000 + i), f'Work {i}', f'Author {i // 100}'),
                    str(900000 + i // 100)) for i in range(49999)))
    client = Client(ui.page('/_history_large_lifecycle'))
    try:
        with client:
            view = LibraryView(services)
            view.open_author('saved-author')
        for expected in (1, 2):
            with client:
                view.open_page(art.work_id, 0)
                assert view._viewer_state.viewer_open
                view._image_loaded(SimpleNamespace(args=view._image_url))
            for _ in range(100):
                rows = await services.learning.view_history()
                if rows and rows[0]['open_count'] == expected:
                    break
                await asyncio.sleep(.01)
            assert rows[0]['open_count'] == expected
            with client:
                view.refresh_view_history()
                assert view._reload_after_viewer
                view.close_viewer()
            await settled(view)
            with client:
                assert not view._viewer_state.viewer_open
                assert view.state.selected_author_id == 'saved-author'
                assert view.state.selected_author.view_count == expected
                assert (art.work_id, 0) in view.page_cards
        await services.learning.clear_view_history(await services.learning.view_history())
        with client:
            view.refresh_view_history()
        await settled(view)
        with client:
            assert view.state.selected_author.view_count == 0
            assert view.state.selected_author_id == 'saved-author'
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_large_history_return(tmp_path):
    services = ApplicationServices(1, learning_sandbox=tmp_path)
    services.library = LibrarySnapshot(tuple(
        LibraryWork(Artwork(str(800000 + i), f'Work {i}', f'Author {i // 100}',
                            author_id=str(900000 + i // 100), viewed=False),
                    str(900000 + i // 100))
        for i in range(50000)))
    client = Client(ui.page('/_history_large'))
    samples = []
    profile = cProfile.Profile()
    try:
        with client:
            view = LibraryView(services)
            view.open_author('900000')
        for _ in range(3):
            art = services.library.works[0].artwork
            start = time.perf_counter()
            await services.learning.record_view(art.work_id, artwork=art)
            recorded = time.perf_counter()
            with client:
                profile.enable()
                view.refresh_view_history()
                profile.disable()
            end = time.perf_counter()
            await settled(view)
            samples.append({'record_ms': (recorded-start)*1000, 'return_ms': (end-recorded)*1000})
            assert view.state.selected_author_id == '900000'
            assert view.state.selected_author.view_count == len(samples)
            assert view.state.visible_pages[0].work.work_id == art.work_id
        if os.environ.get('PV_HISTORY_EVIDENCE'):
            out = Path(os.environ['PV_HISTORY_EVIDENCE'])
            out.mkdir(exist_ok=True)
            (out/'samples.json').write_text(json.dumps(samples, indent=2), encoding='utf8')
            stream = io.StringIO()
            pstats.Stats(profile, stream=stream).sort_stats('cumulative').print_stats(28)
            (out/'profile.txt').write_text(stream.getvalue(), encoding='utf8')
    finally:
        client.delete()
        services.close()
