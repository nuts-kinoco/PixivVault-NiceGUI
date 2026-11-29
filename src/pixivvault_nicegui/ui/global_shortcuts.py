"""フォーカスが外れていても学習・画集ビューアのショートカットを届けるページ全体のキー中継。"""
from __future__ import annotations

from pathlib import Path

from nicegui import ui

GLOBAL_SHORTCUTS_JS = Path(__file__).with_name('global_shortcuts.js').read_text(encoding='utf-8')


def install_global_shortcuts(client) -> None:
    """1 クライアントにつき 1 回だけ document レベルのキー中継スクリプトを登録する。"""
    if client is None or getattr(client, '_pv_global_shortcuts', False):
        return
    client._pv_global_shortcuts = True
    if client.has_socket_connection:
        client.run_javascript(GLOBAL_SHORTCUTS_JS)
    else:
        with client:
            ui.add_head_html(f'<script>{GLOBAL_SHORTCUTS_JS}</script>')
