"""Rev7 accessibility contract, tested on actual in-process NiceGUI elements."""
from contextlib import contextmanager
from threading import Event

import asyncio
import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.author_media_view import AuthorMediaView
from pixivvault_nicegui.ui.duplicate_view import DuplicateView
from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView
from pixivvault_nicegui.ui.job_views import DownloadView, QueueView
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.unified_download_view import TYPE_TOOLTIPS, UnifiedDownloadView
from test_author_media_view import parent as author_media_parent
from test_duplicate_view import StubSource


@pytest.fixture
def scene(monkeypatch):
    @contextmanager
    def build(factory, services=None):
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        own_services = services is None
        if own_services:
            services = ApplicationServices(count=1)
        client = Client(ui.page('/_rev7_accessible_names'))
        view = None
        try:
            with client:
                view = factory(services)
                yield client, view
        finally:
            if view is not None:
                view.close()
            client.delete()
            if own_services:
                services.close()
    return build


@pytest.mark.asyncio
@pytest.mark.parametrize(('factory','testid','label','placeholder'), [
    (QueueView, 'queue-search', 'ダウンロードキューを検索', '作者名・作品IDで絞り込む'),
    (lambda s: QueueView(s, failed_only=True, alongside_legacy=True),
     'managed-failed-search', '失敗したジョブを検索', 'タイトル・IDで検索'),
    (DownloadView, 'download-search', 'ダウンロード候補を検索', '作品名・作者・IDで絞り込む'),
    (FailedRecordsView, 'failed-search', '失敗記録を検索', 'タイトル・IDで検索'),
    (lambda _s: DuplicateView(StubSource()), 'duplicate-search', '重複整理で作者名・IDを検索', '作者名・IDで絞り込む'),
    (LibraryView, 'library-filter-tag-input', '絞り込むタグを入力', 'タグを追加'),
    (LearningView, 'learning-review-period', '学習の振り返り期間', None),
    (lambda _s: AuthorMediaView(author_media_parent()[0]), 'author-zip-choice', 'この作者のZIP保存設定', None),
], ids=['queue','failed-queue','download-demo','failed-records','duplicate','library-tag','learning-period','author-ZIP'])
async def test_search_and_selection_controls_have_nonvisual_names(scene, factory, testid, label, placeholder):
    with scene(factory) as (client, _view):
        control, = (e for e in client.elements.values() if e.props.get('data-testid') == testid)
        assert not control.props.get('label')
        if placeholder is not None:
            assert control.props.get('placeholder') == placeholder
            assert isinstance(control, ui.input)
            assert control.props.get('aria-label') == label
        else:
            assert isinstance(control, ui.select)
            native_id = control.props.get('for')
            assert native_id == f'{control.html_id}-combobox'
            native_label, = (e for e in client.elements.values()
                             if isinstance(e, ui.html) and e.props.get('tag') == 'label'
                             and e.props.get('for') == native_id)
            assert native_label.content == label
            assert native_label.style['position'] == 'absolute'
            assert native_label.style['clip'] == 'rect(0,0,0,0)'


@pytest.mark.asyncio
async def test_queue_row_selection_name_follows_visible_job_title(scene, tmp_path):
    from types import SimpleNamespace

    release = Event()
    def runner(_job, controls):
        while not release.wait(.01):
            controls.checkpoint()
        return 'fixture-receipt'

    jobs = JobService(runner, storage=tmp_path / 'rev7-jobs.sqlite')
    job = jobs.enqueue('demo', '101', title='最初の作品（"試験"）')
    presented = {}
    services = SimpleNamespace(jobs=jobs, artworks=(), queue_log=None,
                               managed_job_author_names=lambda _rows: presented)
    try:
        with scene(QueueView, services) as (_client, view):
            row = view.rows[job.job_id]
            checkbox = row['checkbox']
            assert not checkbox.props.get('label')
            assert not checkbox.visible
            assert checkbox.props.get('aria-label') == 'ジョブを選択：最初の作品（"試験"）（対象ID 101）'
            presented[job.job_id] = '後から届いた表示名'
            view.refresh()
            assert view.rows[job.job_id]['checkbox'] is checkbox
            assert checkbox.props.get('aria-label') == 'ジョブを選択：後から届いた表示名（対象ID 101）'
    finally:
        release.set()
        jobs.close()



@pytest.mark.asyncio
@pytest.mark.parametrize(('kind','targets','visible_title','expected_suffixes'), [
    ('pixiv-illust', ('101', '102'), '同じ作者', ('作品ID 101', '作品ID 102')),
    ('novel-export', ('101:TXT', '101:EPUB'), '小説 101', ('小説 · TXT · ID 101', '小説 · EPUB · ID 101')),
], ids=['same-author', 'same-novel-with-two-formats'])
async def test_queue_selection_distinguishes_rows_with_the_same_title(
        scene, tmp_path, kind, targets, visible_title, expected_suffixes):
    from types import SimpleNamespace

    release = Event()
    def runner(_job, controls):
        while not release.wait(.01):
            controls.checkpoint()
        return 'fixture-receipt'

    jobs = JobService(runner, storage=tmp_path / 'same-author-jobs.sqlite')
    first = jobs.enqueue(kind, targets[0], title='作品1')
    second = jobs.enqueue(kind, targets[1], title='作品2')
    same_author = {job.job_id: visible_title for job in (first, second)} if kind == 'pixiv-illust' else {}
    services = SimpleNamespace(jobs=jobs, artworks=(), queue_log=None,
                               managed_job_author_names=lambda _rows: same_author)
    try:
        with scene(QueueView, services) as (_client, view):
            view.enter_selection()
            for job, suffix in zip((first, second), expected_suffixes):
                row = view.rows[job.job_id]
                assert row['title'].text == visible_title
                assert row['checkbox'].props.get('aria-label') == f'ジョブを選択：{visible_title}（{suffix}）'
            view._select_job_event(SimpleNamespace(args={
                'epoch': str(view.epoch),
                'selectionRevision': str(view.selection_revision),
                'viewGeneration': str(view.view_generation),
                'value': True,
            }), second.job_id)
            assert view.selected == {second.job_id}
            assert not view.rows[first.job_id]['checkbox'].value
            assert view.rows[second.job_id]['checkbox'].value
    finally:
        release.set()
        jobs.close()


@pytest.mark.asyncio
async def test_unified_pager_icon_buttons_have_explicit_names(scene):
    with scene(UnifiedDownloadView) as (_client, view):
        for button, label in [(view.prev_button, '前の50人'), (view.next_button, '次の50人')]:
            assert button.props.get('title') == label
            assert button.props.get('aria-label') == label


@pytest.mark.asyncio
async def test_unified_target_type_name_includes_the_current_visible_icon_state(scene):
    with scene(UnifiedDownloadView) as (_client, view):
        for kind, visible_hint in TYPE_TOOLTIPS.items():
            view.target_type = kind
            view.render_controls()
            assert view.type_button.props.get('title') == visible_hint
            assert view.type_button.props.get('aria-label') == f'取得する作品種別を切り替える（現在：{visible_hint}）'


@pytest.mark.asyncio
async def test_unified_pause_name_changes_to_resume_along_with_the_icon(scene):
    with scene(UnifiedDownloadView) as (_client, view):
        for state, label, icon in [('running','一時停止','pause'), ('paused','再開','play_arrow')]:
            view.run_state = state
            view.render_controls()
            assert view.pause_button.props.get('title') == label
            assert view.pause_icon.props.get('name') == icon
            assert view.pause_button.props.get('aria-label') == label
