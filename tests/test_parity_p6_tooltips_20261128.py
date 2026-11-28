"""P6: 省略表示の tooltip・title 付与と、空き幅での全文表示の回帰テスト。"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.duplicate_inspection import DuplicateGroup, DuplicatePage, DuplicateScan
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui import theme
from pixivvault_nicegui.ui.duplicate_view import DuplicateView
from pixivvault_nicegui.ui.job_views import DownloadView
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
from pixivvault_nicegui.ui.unified_download_view import CSS as UNIFIED_CSS
from test_external_vault_ui import setup as setup_personal_ranking
from z_learning_support_20261118 import open_discovery_view


def _tooltips_of(element) -> list[str]:
    return [
        child.text
        for child in element.descendants()
        if isinstance(child, ui.tooltip)
    ]


def _make_sample_artwork(work_id: str = '1001') -> Artwork:
    return Artwork(
        work_id=work_id,
        title='とても長い作品タイトルで画面端では省略される可能性がある作品名テスト',
        author='とても長い作者名テスト',
        author_id='5001',
        page_count=1,
        tags=('タグ1', 'タグ2', 'タグ3', 'タグ4', 'タグ5', 'タグ6'),
        description='テスト説明文',
        create_date='2026-11-28',
        bookmark_count=123,
    )


def test_card_grid_js_binds_title_attributes_for_all_layouts():
    js_path = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui' / 'ui' / 'card_grid.js'
    source = js_path.read_text(encoding='utf-8')
    # 4 レイアウトすべてで題名・作者名に :title が直接バインドされていること
    assert source.count(':title="card.title"') >= 4
    assert source.count(':title="card.author"') >= 2
    assert ':title="card.managed"' in source
    assert ':title="card.count"' in source


@pytest.mark.asyncio
async def test_learning_trend_tag_uses_available_width_and_has_tooltip(tmp_path, monkeypatch):
    assert '.pv-trend-tag' in theme.CSS
    assert 'min-width:84px' in theme.CSS
    assert 'max-width:calc(' in theme.CSS

    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=2, route='/_p6_learning_trend')
    try:
        long_tag = 'すごく長いタグ名で84px固定だと途中で切れて全文が読めないタグ'
        view._render_trend({
            'judged': 10,
            'ready': True,
            'rows': [
                {'tag': long_tag, 'display': long_tag, 'score': 1.0,
                 'like_count': 4, 'shown_count': 5, 'at_cap': False},
            ],
        })
        tag_labels = [
            el for el in view.trend_content.descendants()
            if isinstance(el, ui.label) and el.text == long_tag
        ]
        assert len(tag_labels) == 1
        label = tag_labels[0]
        assert 'pv-trend-tag' in label.classes
        assert label.style.get('width') != '84px'
        assert label.props.get('title') == long_tag
        assert long_tag in _tooltips_of(label)

        # 準備前（local_seed_rows）にも title と tooltip があること
        seed_tag = 'ローカル保存由来のとても長いシードタグ名'
        view._render_trend({
            'judged': 0,
            'ready': False,
            'rows': (),
            'local_seed_rows': ({'tag': seed_tag, 'display': seed_tag, 'count': 7},),
        })
        seed_labels = [
            el for el in view.trend_content.descendants()
            if isinstance(el, ui.label) and el.text == seed_tag
        ]
        assert len(seed_labels) == 1
        assert seed_labels[0].props.get('title') == seed_tag
        assert seed_tag in _tooltips_of(seed_labels[0])
    finally:
        await cleanup()


def test_learning_review_and_candidate_meta_expose_full_text_via_title_and_tooltip():
    art = _make_sample_artwork('2001')
    services = ApplicationServices(count=4)
    services.artworks = (art,)
    client = Client(ui.page('/_p6_learning_review'))
    try:
        with client:
            view = LearningView(services)
            view.refresh()
            # 候補タグは元版・既存契約どおり先頭4件が title に同期されること
            assert view.candidate_tags.props.get('title') == '・'.join(art.tags[:4])

            # summary_status にも title が同期されること
            view.summary_status.set_text('')
            view._set_summary_status('説明文の表示に失敗しました。再試行できます。')
            assert view.summary_status.props.get('title') == '説明文の表示に失敗しました。再試行できます。'

            # 振り返りカードが狭い 1000px 固定に制限されていないこと
            review_cards = [
                el for el in view.review_panel.descendants()
                if isinstance(el, ui.card)
            ]
            assert review_cards
            assert review_cards[0].style.get('max-width') != '1000px'

            # 振り返りの作品題名に title と tooltip があること
            long_title = '学習の振り返り一覧で表示されるとても長い作品タイトルテスト'
            view._review_rows = (
                {
                    'work_id': art.work_id,
                    'verdict': 'like',
                    'title': long_title,
                    'judged_at': datetime.now().isoformat(),
                },
            )
            view._discovery_image_ids = {art.work_id}
            view._review_open = True
            view._render_review()
            title_labels = [
                el for el in view.review_bodies[True].descendants()
                if isinstance(el, ui.label) and el.text == long_title
            ]
            assert len(title_labels) == 1
            assert title_labels[0].props.get('title') == long_title
            assert long_title in _tooltips_of(title_labels[0])
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_personal_ranking_candidate_tags_have_tooltip_and_title(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, vault, _, _ = setup_personal_ranking(tmp_path)
    client = Client(ui.page('/_p6_personal_ranking'))
    try:
        with client:
            view = PersonalRankingView(services)
            long_tag = 'すごく長いよく効くタグ候補名テスト'
            view._render_candidate_tags({'trend_rows': [{'tag': long_tag, 'display': long_tag}]})
            for host in (view.trend_row, view.candidates_menu):
                buttons = [el for el in host.default_slot.children if isinstance(el, ui.button)]
                assert len(buttons) == 1
                btn = buttons[0]
                title = btn.props.get('title', '')
                assert long_tag in title
                assert 'クリックでタグへ追加' in title
                tips = _tooltips_of(btn)
                assert any('クリックでタグへ追加' in t for t in tips)
            view.close()
            task = getattr(view, '_context_task', None)
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
    finally:
        client.delete()
        vault.close()
        services.close()


def test_other_views_truncating_labels_expose_full_text_titles():
    # 1. UnifiedDownloadView: CSS の作者名幅が可変で、行要素とサマリーに title が付くこと
    assert '.pv-ud-c-name { flex:1 1 210px;' in UNIFIED_CSS
    assert '.pv-ud-c-name { flex:0 0 210px;' not in UNIFIED_CSS

    art = _make_sample_artwork('3001')
    services = ApplicationServices(count=4)
    services.artworks = (art,)
    client = Client(ui.page('/_p6_other_views'))
    try:
        with client:
            # 2. DownloadView (job_views.py)
            dl = DownloadView(services)
            dl.selected.add(art.work_id)
            dl.render()
            dl_titles = [
                el for el in dl.root.descendants()
                if isinstance(el, ui.label) and 'pv-job-title' in el.classes and el.text == art.title
            ]
            assert len(dl_titles) == 2  # 候補一覧 + 選択対象
            assert all(el.props.get('title') == art.title for el in dl_titles)

            # 3. DuplicateView グループ見出し
            dup = DuplicateView(None)
            long_author = '重複グループ見出し用のとても長い作者名テスト'
            item = DuplicatePage(
                work_id='3001',
                page=0,
                author_id='9001',
                author_name=long_author,
                relative_receipt='r.json',
                receipt_sha256='a',
                image_sha256='b',
                width=1000,
                height=1000,
                file_size=12345,
                thumb_b64=None,
                filename='very_long_filename.png',
            )
            dup.scan_result = DuplicateScan(
                scan_id='s1',
                snapshot_sha256='h',
                groups=(DuplicateGroup(group_id='g1', author_id='9001', author_name=long_author, items=(item,), edges=()),),
                scanned_files=1,
                unreadable=(),
                skipped_authors=(),
            )
            dup.render()
            expected_heading = f'{long_author} · 1枚'
            headings = [
                el for el in dup.rows.descendants()
                if isinstance(el, ui.label) and el.text == expected_heading
            ]
            assert len(headings) == 1
            assert headings[0].props.get('title') == expected_heading

            # 4. LibraryView detail_title
            lib = LibraryView(services)
            assert lib.state.visible_authors
            first_author = lib.state.visible_authors[0]
            assert lib.state.open_author(first_author.author_id)
            lib.render_pages()
            assert lib.detail_title.props.get('title') == lib.detail_title.text
            assert first_author.name in lib.detail_title.props.get('title', '')

            # 5. UnifiedDownloadView _render_band が実要素 band_summary に title を設定すること
            from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
            from pixivvault_nicegui.unified_download_state import RunProgress
            ud = UnifiedDownloadView.__new__(UnifiedDownloadView)
            ud.closed = False
            ud.progress = RunProgress(())
            ud.run_state = ud.band_state = 'idle'
            ud.resumable = None
            ud.band_error = ''
            ud.band_status = ui.label('')
            ud.resume_button = ui.button('再開')
            ud.discard_button = ui.button('破棄')
            ud.mode, ud.bm_hierarchical = 'bookmark', False
            ud._save_label = lambda: 'isolated-root'
            ud.notice_text = '長い通知テキストがサマリーへ反映される'
            ud.band_summary = ui.label('')
            ud.bar = ui.element('div')
            ud.bar_fill = ui.element('div')
            ud.render_band_boxes = lambda: None
            ud._render_band()
            assert ud.band_summary.props.get('title') == ud.notice_text
    finally:
        client.delete()
        services.close()


def test_source_checks_for_managed_novel_ugoira_shell_and_unified_titles():
    ui_dir = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui' / 'ui'
    managed = (ui_dir / 'managed_download_view.py').read_text(encoding='utf-8')
    assert "props['title'] = record.title" in managed or 'props["title"] = record.title' in managed

    novel = (ui_dir / 'novel_save_view.py').read_text(encoding='utf-8')
    assert "props['title'] = entry.title" in novel or 'props["title"] = entry.title' in novel

    ugoira = (ui_dir / 'ugoira_view.py').read_text(encoding='utf-8')
    assert "props['title'] =" in ugoira or 'props["title"] =' in ugoira

    shell = (ui_dir / 'shell.py').read_text(encoding='utf-8')
    assert "props['title'] = text" in shell or 'props["title"] = text' in shell

    unified = (ui_dir / 'unified_download_view.py').read_text(encoding='utf-8')
    assert 'self.band_summary.props["title"] = summary' in unified
    assert 'self.box_values["now"].props["title"] = now_value' in unified
