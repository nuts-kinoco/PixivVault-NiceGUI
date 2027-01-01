"""Source/UI lifecycle model only; no app, files, credentials or network."""
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.startup_tab import STARTUP_TAB_ORDER, shell_tab_key
from pixivvault_nicegui.ui.shell import DemoShell, _DEFERRED_STARTUP_TABS


class _Control:
    is_deleted = False
    def enable(self):
        pass
    def set_text(self, text):
        self.text = text
    def delete(self):
        self.is_deleted = True


class _Context:
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False


def _shell(tab, *, starting_on="download", ready=True, available=True, closing=False):
    async def drain():
        pass
    svc = SimpleNamespace(closing=closing)
    shell = DemoShell.__new__(DemoShell)
    shell.closed = False
    shell.services = svc
    shell._startup = SimpleNamespace(ready=ready, start=lambda owner: None, drain=drain)
    shell._startup_notice = _Control()
    shell._cookie_help = _Control()
    shell._cookie_banner_text = lambda: ""
    shell.root = _Context()
    shell._build_view_history = lambda: None
    shell.view_history_button = _Control()
    shell.automation = SimpleNamespace(settings_button=_Control(), button=_Control(), show_hint=lambda: None)
    shell.buttons = {}
    shell.job_views = {"download": SimpleNamespace(finish_startup=lambda: None)}
    shell.active_tab = starting_on
    # Use the same predeclared supported keys, no fallback request.
    shell._deferred_startup_tab = tab if tab in _DEFERRED_STARTUP_TABS and tab != "download" else None
    shell._tab_available = lambda tab: available
    called = []
    shell.show = called.append
    return shell, called


def test_rev42_original_tab_contract_plus_previous_bookmark_addition():
    assert STARTUP_TAB_ORDER == (
        "unified", "queue", "failed", "history", "discovery", "dedup",
        "ranking", "library", "recommend"
    )
    assert _DEFERRED_STARTUP_TABS == {shell_tab_key(key) for key in STARTUP_TAB_ORDER} | {"bookmarks"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tab", [
    "queue", "failed", "history", "learning", "dedup", "ranking",
    "library", "recommend", "bookmarks",
])
async def test_rev42_opens_eligible_configured_tab_once_after_startup(tab):
    shell, called = _shell(tab)
    assert called == []
    await shell._finish_startup()
    await shell._finish_startup()
    assert called == [tab]
    assert shell._deferred_startup_tab is None


@pytest.mark.asyncio
@pytest.mark.parametrize("inputs", [
    {"tab": "download"}, {"tab": "personal"}, {"tab": "scheduler"},
    {"tab": "metadata"}, {"tab": "recommend", "available": False},
    {"tab": "ranking", "ready": False}, {"tab": "bookmarks", "closing": True},
    {"tab": "history", "starting_on": "queue"},
])
async def test_rev42_preserves_default_unavailable_or_newer_navigation(inputs):
    shell, called = _shell(**inputs)
    await shell._finish_startup()
    assert called == []
