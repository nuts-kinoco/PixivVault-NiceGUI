"""UC-094: 隔離（ごみ箱）済み作品一覧の読み取り専用表示・除外整合・異常コピー別表示の受け入れテスト。"""
from __future__ import annotations

from hashlib import sha256
import re
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_quarantine import (
    QuarantineIssueEntry, QuarantineListing, QuarantineSnapshot, QuarantineWorkEntry,
)
from pixivvault_nicegui.ui.duplicate_view import DuplicateView, TRASH_LIST_PAGE_SIZE
from test_managed_quarantine import owned, plan_for
from test_required_legacy_duplicates import select, setup as setup_legacy


def _tree_hashes(root):
    return {
        path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in root.rglob('*') if path.is_file()
    }


def _texts(container):
    return [getattr(node, 'text', '') for node in container.descendants() if hasattr(node, 'text')]


def _by_testid(container, testid):
    return [
        node for node in container.descendants()
        if getattr(node, 'props', None) is not None and node.props.get('data-testid') == testid
    ]


def _excluded_pages_from_library(writer):
    """通常の一覧（visible_source_pages）から除外中の1始まりページ集合を作品IDごとに算出する。"""
    result = {}
    for _, receipt, _ in writer.saved_receipts(verify_pages=False):
        wid = receipt['work_id']
        visible = set(writer.visible_source_pages(wid))
        excluded = tuple(page + 1 for page in range(receipt['page_count']) if page not in visible)
        if excluded:
            result[wid] = excluded
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['copy', 'move'])
async def test_uc094_quarantined_works_appear_in_readonly_list_and_match_exclusions(owned, mode):
    writer, source, _ = owned
    source.execute(
        plan_for(source, '123:2', '223:1'),
        operation_id='a' * 32,
        mode=mode,
        confirmed_move=(mode == 'move'),
    )
    before = _tree_hashes(writer.root)
    client = Client(ui.page(f'/_uc094_basic_{mode}'))
    view = None
    try:
        with client:
            view = DuplicateView(source)
            view.set_active(True)
            await view.open_trash()
            assert view.trash_list_section.value is False
            await view.open_trash_list()
            assert view.trash_list_section.value is True

            rows = _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')
            assert len(rows) == 2
            by_wid = {row.props.get('data-work-id'): ' '.join(_texts(row)) for row in rows}
            assert set(by_wid) == {'123', '223'}

            # 隔離していない作品は一覧に出ない。
            assert '124' not in by_wid and '224' not in by_wid

            # 作品名・作者・作品ID・ページ数・隔離日時が表示されていること。
            assert 'Synthetic 123' in by_wid['123']
            assert 'Synthetic author' in by_wid['123']
            assert 'ID: 123' in by_wid['123']
            assert '1 / 全3ページ' in by_wid['123']
            assert 'p.2' in by_wid['123']
            assert re.search(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}', by_wid['123'])

            assert 'Synthetic 223' in by_wid['223']
            assert 'Synthetic author' in by_wid['223']
            assert 'ID: 223' in by_wid['223']
            assert '1 / 全1ページ' in by_wid['223']
            assert 'p.1' in by_wid['223']

            # 読み取り専用（一覧行内に削除・復元ボタンを混ぜない）。
            for row in rows:
                assert not any(isinstance(node, ui.button) for node in row.descendants())

            # 問題コピーが無いため、異常コピー別表示セクションは非表示。
            assert not view.trash_issues_section.visible

            # 通常の一覧から除外中のページ集合と 1 対 1 で一致。
            listing = source.quarantine_entries()
            assert {w.work_id: w.excluded_pages for w in listing.works} == _excluded_pages_from_library(writer)
            assert sum(len(w.excluded_pages) for w in listing.works) == source.quarantine_snapshot().excluded_pages
        assert _tree_hashes(writer.root) == before
    finally:
        if view is not None:
            view.close()
        client.delete()


@pytest.mark.asyncio
async def test_uc094_missing_and_corrupt_copies_shown_separately_matching_counts(owned):
    writer, source, _ = owned
    op_id = 'b' * 32
    source.execute(plan_for(source, '123:2', '123:3', '223:1'), operation_id=op_id)
    folder = writer.quarantine.operations / op_id
    # 123:2 をサイズ変更で破損、123:3 をファイル削除で実体不明にする。223:1 は健全。
    (folder / '123-p2.png').write_bytes(b'corrupted-size')
    (folder / '123-p3.png').unlink()

    before = _tree_hashes(writer.root)
    snap = source.quarantine_snapshot()
    assert (snap.copy_count, snap.corrupt_count, snap.missing_count, snap.excluded_pages) == (1, 1, 1, 3)

    listing = source.quarantine_entries()
    assert listing.corrupt_count == snap.corrupt_count == 1
    assert listing.missing_count == snap.missing_count == 1
    assert listing.excluded_pages == snap.excluded_pages == 3
    assert {w.work_id: w.excluded_pages for w in listing.works} == _excluded_pages_from_library(writer)

    client = Client(ui.page('/_uc094_missing_corrupt'))
    view = None
    try:
        with client:
            view = DuplicateView(source)
            view.set_active(True)
            await view.open_trash()
            await view.open_trash_list()

            # 隔離済み作品一覧（通常一覧から除外中の作品すべて）
            work_rows = _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')
            assert {row.props.get('data-work-id') for row in work_rows} == {'123', '223'}

            # 壊れた・実体不明の隔離コピーは別セクションに理由つきで表示される。
            assert view.trash_issues_section.visible
            issue_rows = _by_testid(view.trash_issues_rows, 'duplicate-trash-issue-row')
            assert len(issue_rows) == 2
            by_kind = {row.props.get('data-issue-kind'): ' '.join(_texts(row)) for row in issue_rows}
            assert set(by_kind) == {'corrupt', 'missing'}

            assert 'ID: 123' in by_kind['corrupt'] and 'p.2' in by_kind['corrupt']
            assert 'Synthetic 123' in by_kind['corrupt']
            assert 'サイズ' in by_kind['corrupt'] or '一致しません' in by_kind['corrupt']

            assert 'ID: 123' in by_kind['missing'] and 'p.3' in by_kind['missing']
            assert 'Synthetic 123' in by_kind['missing']
            assert '見つかりません' in by_kind['missing']

            heading = ' '.join(_texts(view.trash_issues_section))
            assert '破損 1件' in heading and '実体不明 1件' in heading
        assert _tree_hashes(writer.root) == before
    finally:
        if view is not None:
            view.close()
        client.delete()


@pytest.mark.asyncio
async def test_uc094_unconfirmed_manifest_and_hash_corruption_reported_with_reason(owned):
    writer, source, _ = owned
    op_a = 'c' * 32
    op_b = 'd' * 32
    source.execute(plan_for(source, '123:2'), operation_id=op_a)
    source.execute(plan_for(source, '223:1'), operation_id=op_b)
    # op_a の manifest.json を削除（unconfirmed）、op_b のコピーを同サイズで1バイト反転（sha256 不一致）。
    (writer.quarantine.operations / op_a / 'manifest.json').unlink()
    copy_b = writer.quarantine.operations / op_b / '223-p1.png'
    raw = copy_b.read_bytes()
    copy_b.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])

    snap = source.quarantine_snapshot()
    assert (snap.unconfirmed_count, snap.corrupt_count, snap.excluded_pages) == (1, 1, 2)

    client = Client(ui.page('/_uc094_unconfirmed_sha'))
    view = None
    try:
        with client:
            view = DuplicateView(source)
            view.set_active(True)
            await view.open_trash()
            await view.open_trash_list()

            assert view.trash_issues_section.visible
            issue_rows = _by_testid(view.trash_issues_rows, 'duplicate-trash-issue-row')
            by_kind = {row.props.get('data-issue-kind'): ' '.join(_texts(row)) for row in issue_rows}
            assert set(by_kind) == {'corrupt', 'unconfirmed'}
            assert 'ID: 223' in by_kind['corrupt'] and '内容' in by_kind['corrupt']
            assert 'ID: 123' in by_kind['unconfirmed'] and '台帳' in by_kind['unconfirmed']

            listing = source.quarantine_entries()
            state = writer._generations.state_snapshot(verify_quarantine_payloads=False, tolerate_missing=True)
            expected_excluded = {
                wid: tuple(sorted(int(p) + 1 for p in pages))
                for wid, pages in state['exclusions'].items()
            }
            assert {w.work_id: w.excluded_pages for w in listing.works} == expected_excluded
            assert listing.excluded_pages == snap.excluded_pages == 2
    finally:
        if view is not None:
            view.close()
        client.delete()


@pytest.mark.asyncio
async def test_uc094_legacy_quarantine_works_and_issues_listed_without_side_effects(tmp_path, monkeypatch):
    source, legacy, owner, *_ = setup_legacy(tmp_path)
    try:
        source.execute(select(source, {'1', '2', '3'}), operation_id='e' * 32)
        state = legacy.state()
        paths = [legacy._path(item['copy']) for item in state['exclusions'].values()]
        paths[1].write_bytes(b'broken-legacy')
        paths[2].unlink()
        before = _tree_hashes(tmp_path)
        monkeypatch.setattr(legacy._physical, 'recover', lambda **kw: pytest.fail('listing must not recover/write'))

        snap = source.quarantine_snapshot()
        assert (snap.copy_count, snap.corrupt_count, snap.missing_count, snap.excluded_pages) == (1, 1, 1, 3)

        listing = source.quarantine_entries()
        assert (listing.copy_count, listing.corrupt_count, listing.missing_count, listing.excluded_pages) == (1, 1, 1, 3)
        assert sum(len(w.excluded_pages) for w in listing.works) == 3

        client = Client(ui.page('/_uc094_legacy'))
        view = None
        try:
            with client:
                view = DuplicateView(source)
                view.set_active(True)
                await view.open_trash()
                await view.open_trash_list()

                work_rows = _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')
                assert len(work_rows) == 3
                issue_rows = _by_testid(view.trash_issues_rows, 'duplicate-trash-issue-row')
                assert {row.props.get('data-issue-kind') for row in issue_rows} == {'corrupt', 'missing'}
        finally:
            if view is not None:
                view.close()
            client.delete()
        assert _tree_hashes(tmp_path) == before
    finally:
        source.close()
        owner.close()


@pytest.mark.asyncio
async def test_uc094_pagination_handles_many_quarantined_works():
    total = TRASH_LIST_PAGE_SIZE + 5
    works = tuple(
        QuarantineWorkEntry(
            work_id=str(1000 + i),
            title=f'作品タイトル {i}',
            author_id='77',
            author_name='テスト作者',
            excluded_pages=(1,),
            total_pages=2,
            quarantined_at='2026-12-10T10:00:00Z',
            healthy_count=1,
        )
        for i in range(total)
    )
    snap = QuarantineSnapshot('ready', total, total * 1024, total, None, 'rev1', 0, 0, 0, total, total * 1024)
    listing = QuarantineListing('ready', 'rev1', works, (), total, copy_count=total)
    stub = SimpleNamespace(
        undecidable_available=False,
        quarantine_snapshot=lambda: snap,
        quarantine_entries=lambda: listing,
        recoverable_moves=lambda: (),
    )
    client = Client(ui.page('/_uc094_pagination'))
    view = None
    try:
        with client:
            view = DuplicateView(stub)
            view.set_active(True)
            await view.open_trash()
            await view.open_trash_list()

            assert view.trash_list_pager.visible
            first_page_rows = _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')
            assert len(first_page_rows) == TRASH_LIST_PAGE_SIZE
            assert '1 / 2' in view.trash_list_page_label.text

            view.set_trash_list_page(1)
            second_page_rows = _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')
            assert len(second_page_rows) == 5
            assert '2 / 2' in view.trash_list_page_label.text
            assert second_page_rows[-1].props.get('data-work-id') == str(1000 + total - 1)
    finally:
        if view is not None:
            view.close()
        client.delete()


@pytest.mark.asyncio
async def test_uc094_existing_restore_and_empty_actions_remain_unchanged_and_sync_list(owned):
    writer, source, _ = owned
    source.execute(plan_for(source, '123:2'), operation_id='1' * 32, mode='move', confirmed_move=True)
    source.execute(plan_for(source, '223:1'), operation_id='2' * 32, mode='copy')

    client = Client(ui.page('/_uc094_restore_empty'))
    view = None
    try:
        with client:
            view = DuplicateView(source)
            view.set_active(True)
            await view.open_trash()
            await view.open_trash_list()
            assert {r.props.get('data-work-id') for r in _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')} == {'123', '223'}

            # 既存の物理移動復元フローがそのまま動くこと。
            assert len(view._trash_moves) == 1
            view.confirm_restore(view._trash_moves[0])
            assert view.restore_dialog.value
            await view.execute_restore()
            # 復元後は通常一覧に戻り、123 が隔離一覧から消えて 223 のみ残る。
            assert writer.visible_source_pages('123') == (0, 1, 2)
            assert {r.props.get('data-work-id') for r in _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')} == {'223'}

            # 既存の件数入力→空にするフローがそのまま動くこと（223 + 復元済み控え123 = 2件）。
            expected_purgeable = source.quarantine_snapshot().purgeable_count
            assert expected_purgeable == 2
            assert not view.trash_empty_button.enabled
            view.trash_confirm_count.set_value(str(expected_purgeable))
            assert view.trash_empty_button.enabled
            await view.empty_trash()
            assert not view.trash_dialog.value

            # 空にした後も除外記録は維持され、通常一覧から除外中の 223 が一覧に出る。
            await view.open_trash()
            await view.open_trash_list()
            rows = _by_testid(view.trash_list_rows, 'duplicate-trash-work-row')
            assert {r.props.get('data-work-id') for r in rows} == {'223'}
            assert 'コピー削除済み' in ' '.join(_texts(rows[0]))
            assert not view.trash_issues_section.visible
    finally:
        if view is not None:
            view.close()
        client.delete()
