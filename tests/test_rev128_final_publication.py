import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
import pytest

@pytest.mark.parametrize('stale', (False, True))
def test_final_publication_reaches_already_open_media_library(stale):
    asyncio.run(_probe(stale))

async def _probe(stale):
    from pixivvault_nicegui.ui.shell import DemoShell
    class Control:
        is_deleted = False
        text = ''
        def set_text(self, text): self.text = text
        def enable(self): pass
        def set_enabled(self, _value): pass
        def delete(self): self.is_deleted = True
    completed = asyncio.Event()
    class Startup:
        ready, failed, background_done = True, False, False
        background_cancelled = False
        def settings_block_reason(self, _services):
            return None if self.background_done else 'verifying'
        def start(self, _services): pass
        async def drain(self, *, include_background=False):
            if include_background:
                await completed.wait()
                self.background_done = True
    startup, notice, reason = Startup(), Control(), Control()
    generation = object()
    from pixivvault_nicegui.ui.media_views import MediaLibraryView
    reloads = []
    library = object.__new__(MediaLibraryView)
    library.active, library.closed, library.selected = True, False, 'illustration'
    library.views = {'illustration': SimpleNamespace(active=True, reload=lambda **kwargs: reloads.append(kwargs)), 'novel': SimpleNamespace(active=False)}
    child = library.views['illustration']
    child.explicit_save_refreshed = lambda: child.reload(preserve=True, after_viewer=True)
    shell = SimpleNamespace(closed=False, services=SimpleNamespace(
            closing=False, preferences=object(), preference_consumers=lambda: (), media_startup=startup,
            _explicit_save_views=(library.views['illustration'],)),
        _startup=startup, _settings_generation=lambda: generation if startup.background_done else None,
        _startup_notice=notice, _startup_preferences_view=SimpleNamespace(opened=True,
            sync_startup_editing=lambda token, **options: reason.set_text(
                '保存作品の確認が終わりました' if token is generation else options['reason'])),
        _startup_bookmarks_host=None, _deferred_startup_tab=None, _cookie_help=Control(),
        _cookie_banner_text=lambda: '', root=nullcontext(), _build_view_history=lambda: None,
        view_history_button=Control(), _preferences_available=lambda: False,
        automation=SimpleNamespace(button=Control(), settings_button=Control(), show_hint=lambda: None),
        buttons={}, job_views={}, active_tab='download', _tab_available=lambda _key: True,
        library=library)
    shell._watch_startup_background = lambda: DemoShell._watch_startup_background(shell)
    task = asyncio.create_task(DemoShell._finish_startup(shell))
    await asyncio.sleep(0)
    assert not notice.is_deleted and '確認中' in notice.text
    assert '確認中' in reason.text
    if stale:
        shell.services.media_startup = Startup()
    completed.set()
    await task
    if stale:
        assert not notice.is_deleted and not reloads
        assert '確認中' in reason.text
        return
    assert notice.is_deleted and '確認が終わりました' in reason.text
    assert reloads == [{'preserve': True, 'after_viewer': True}]

