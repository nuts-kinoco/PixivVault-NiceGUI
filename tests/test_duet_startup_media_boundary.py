"""Startup recovery boundaries with in-memory receipts and no media files."""
from pathlib import Path
from contextlib import nullcontext
from dataclasses import dataclass
import asyncio
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import managed_downloads as downloads
from pixivvault_nicegui.managed_ugoira import ManagedUgoiraError, ManagedUgoiraJobs
from pixivvault_nicegui.job_service import JobCancelled
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.save_exports import SaveExports
from pixivvault_nicegui import save_exports


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['error', 'interrupted'])
async def test_background_failure_disables_dependent_actions_and_notifies(mode):
    messages = []
    async def refresh(*, priority_limit):
        return (), ('deferred',)
    def verify(*_args, **_kwargs):
        if mode == 'error':
            raise OSError('test failure')
        return 0, (), True
    services = SimpleNamespace(closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
        refresh_library_snapshot_startup=refresh, verify_managed_works_chunk=verify,
        shared_log=SimpleNamespace(append=lambda text, **kwargs: messages.append((text, kwargs))),
        managed_network_stop=SimpleNamespace(admit_job=lambda _: True), process_rate_stopped=False)
    startup = services.media_startup = NativeMediaStartup(yield_seconds=0)
    startup.start(services)
    await startup.drain(include_background=True)
    assert startup.failed and not startup.ready
    assert not ApplicationServices._check_managed_admission_gate(services, object())
    assert any('確認できませんでした' in message for message, _ in messages)


@pytest.mark.asyncio
async def test_cancelled_background_task_fails_closed():
    messages = []
    async def refresh(*, priority_limit):
        return (), ('first', 'second')
    services = SimpleNamespace(closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
        refresh_library_snapshot_startup=refresh, verify_managed_works_chunk=lambda *_a, **_kw: (1, (), False),
        shared_log=SimpleNamespace(append=lambda text, **_kw: messages.append(text)))
    startup = NativeMediaStartup(chunk_size=1, yield_seconds=30)
    startup.start(services)
    await startup.drain()
    async with asyncio.timeout(3):
        while startup.background_verified_count == 0:
            await asyncio.sleep(0)
    startup.background_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await startup.drain(include_background=True)
    assert startup.failed and not startup.ready and startup.background_cancelled
    assert any('確認できませんでした' in message for message in messages)


def test_priority_snapshot_excludes_deferred_receipts(monkeypatch):
    monkeypatch.setattr(downloads, '_safe_path', lambda *_args, **_kwargs: None)
    owner = downloads.ManagedPixivDownloads.__new__(downloads.ManagedPixivDownloads)
    owner.closed = False
    owner.root = owner.outputs = owner.generation_outputs = Path('unused')
    owner.legacy_quarantine = None
    owner.author_storage = None
    state = {'revision': 'r', 'entries': {
        wid: {'work_id': wid, 'relative_receipt': wid, 'sha256': wid}
        for wid in ('1', '2')}, 'exclusions': {}}
    owner._generations = SimpleNamespace(state_snapshot=lambda: state, _work_token=lambda *_: 'token')
    owner.flush_verify_cache = lambda: None
    owner._receipt = lambda relative, **kwargs: ({'work_id': relative, 'saved_at': relative,
        'page_count': 1, 'files': [{'sha256': 'not-a-stand-in'}]}, relative)
    snapshot, priority, deferred = owner.catalog_snapshot_priority(priority_limit=1)
    assert priority == ('2',) and deferred == ('1',)
    assert [receipt['work_id'] for _, receipt, _ in snapshot.receipts] == ['2']
    assert '1' not in snapshot.source_pages


def test_export_requires_full_receipt_verification():
    checked = []
    def verify(_work_id, *, verify_pages=True):
        checked.append(verify_pages)
        raise ValueError('unverified saved data')
    exports = SaveExports.__new__(SaveExports)
    exports.s = SimpleNamespace(managed_downloads=SimpleNamespace(verified_saved_receipt=verify))
    with pytest.raises(ValueError, match='unverified saved data'):
        exports._static_page_state({'work_id': '1'})
    assert checked == [True]


@pytest.mark.parametrize('operation', ['library', 'ugoira', 'ugoira-play', 'export', 'export-enqueue',
                                       'export-run', 'export-scan', 'export-author-scan',
                                       'export-media-enqueue', 'export-media-scan'])
def test_failed_background_blocks_saved_media_entry_points(operation):
    def unexpected(*_args, **_kwargs):
        pytest.fail('saved media was accessed after startup verification failed')
    services = SimpleNamespace(closing=False, media_startup=SimpleNamespace(failed=True),
        library=object(), discovery=None, learning=None, _retained_ugoira=None,
        ugoira=SimpleNamespace(library=unexpected, playback=unexpected),
        managed_downloads=SimpleNamespace(verified_saved_receipt=unexpected))
    with pytest.raises(RuntimeError, match='確認'):
        if operation == 'library':
            ApplicationServices.library_snapshot(services)
        elif operation == 'ugoira':
            ApplicationServices.saved_ugoira_library(services)
        elif operation == 'ugoira-play':
            ApplicationServices.play_saved_ugoira(services, object())
        else:
            exports = SaveExports.__new__(SaveExports)
            exports.s = services
            if operation == 'export':
                exports._static_page_state({'work_id': '1'})
            elif operation == 'export-enqueue':
                exports.enqueue('static', {})
            elif operation == 'export-run':
                exports.run(object(), object())
            elif operation == 'export-scan':
                exports.scan()
            elif operation == 'export-author-scan':
                exports.scan_authors()
            elif operation == 'export-media-enqueue':
                exports.enqueue_media('ugoira', '1', 'frames')
            else:
                exports.scan_media()


def test_export_already_running_stops_at_next_checkpoint(monkeypatch):
    startup = SimpleNamespace(failed=False)
    exports = SaveExports.__new__(SaveExports)
    exports.s = SimpleNamespace(media_startup=startup)
    exports.root = Path('unused')
    monkeypatch.setattr(save_exports, 'record_io_failure', lambda *_args: None)
    def run(_job, context):
        startup.failed = True
        context.checkpoint()
    exports._run = run
    with pytest.raises(RuntimeError, match='確認'):
        exports.run(SimpleNamespace(kind='static'), SimpleNamespace(checkpoint=lambda: None))


def test_export_checkpoint_preserves_normal_context():
    called = []
    exports = SaveExports.__new__(SaveExports)
    exports.s = SimpleNamespace(media_startup=SimpleNamespace(failed=False))
    def run(_job, context):
        context.checkpoint()
        return context.marker
    exports._run = run
    assert exports.run(SimpleNamespace(kind='static'),
        SimpleNamespace(checkpoint=lambda: called.append(True), marker='result')) == 'result'
    assert called == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_time', ['before', 'before-admission'])
async def test_failed_background_blocks_viewer_page_before_saving(failure_time):
    def unexpected(*_args, **_kwargs):
        pytest.fail('viewer page save started after startup verification failed')
    startup = SimpleNamespace(failed=failure_time == 'before')
    async def run(_reader, save):
        startup.failed = True
        return save()
    owner = SimpleNamespace(save_viewer_page=unexpected)
    services = SimpleNamespace(media_startup=startup, closing=False,
        managed_downloads=owner, live_client=object(), _viewer_page_lock=nullcontext(),
        _run_save_read=run, _export_viewer_saved=lambda saved: saved)
    with pytest.raises(RuntimeError, match='確認'):
        await ApplicationServices.save_viewer_page(services, '1', 0, 1, '2')


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_time', ['before', 'before-admission'])
async def test_failed_background_blocks_viewer_gif_before_saving(monkeypatch, failure_time):
    from pixivvault_nicegui import viewer_gif
    def unexpected(*_args, **_kwargs):
        pytest.fail('viewer GIF save started after startup verification failed')
    monkeypatch.setattr(viewer_gif, 'save_gif', unexpected)
    startup = SimpleNamespace(failed=failure_time == 'before')
    async def run(_reader, save):
        startup.failed = True
        return save()
    services = SimpleNamespace(media_startup=startup, closing=False, managed_downloads=object(),
        live_client=object(), _viewer_page_lock=nullcontext(), _run_save_read=run,
        _export_viewer_saved=lambda saved: saved)
    display = viewer_gif.DisplayedGif(object(), b'', '')
    with pytest.raises(RuntimeError, match='確認'):
        await ApplicationServices.save_viewer_gif(services, display)


def test_source_saved_before_failure_keeps_receipt_and_marks_projection_failed():
    @dataclass(frozen=True)
    class Saved:
        receipt: str
        export_error: bool = False
    services = SimpleNamespace(media_startup=SimpleNamespace(failed=True), save_exports=object())
    result = ApplicationServices._export_viewer_saved(services, Saved('durable'))
    assert result.receipt == 'durable' and result.export_error


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [OSError, JobCancelled])
async def test_ugoira_job_failure_does_not_skip_other_jobs(failure):
    jobs = {jid: SimpleNamespace(job_id=jid, state='done') for jid in ('first', 'second')}
    visited = []
    def recover(job, _checkpoint):
        visited.append(job.job_id)
        if job.job_id == 'first':
            raise failure('test failure')
    owner = SimpleNamespace(_deferred_recover_job_ids=tuple(jobs), _closed=False, _closing=False,
        jobs=SimpleNamespace(retained_job=jobs.get), _recover_one_job=recover, flush_verify_cache=lambda: None)
    async def refresh(*, priority_limit):
        return (), ()
    services = SimpleNamespace(closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
                               refresh_library_snapshot_startup=refresh)
    startup = NativeMediaStartup(yield_seconds=0)
    startup.background_steps.append(lambda: ManagedUgoiraJobs._background_recover_steps(owner))
    startup.start(services)
    await startup.drain(include_background=True)
    assert visited == ['first', 'second']
    assert startup.failed and not startup.ready


@pytest.mark.asyncio
async def test_one_corrupt_ugoira_is_demoted_without_blocking_valid_jobs():
    jobs = {jid: SimpleNamespace(job_id=jid, kind='ugoira-frames', state='done',
                                target_id=jid, result='receipt') for jid in ('bad', 'good')}
    reconciled = []
    def verify(job, _loaded, _checkpoint):
        if job.job_id == 'bad':
            raise ManagedUgoiraError('invalid item')
        return 'receipt'
    owner = SimpleNamespace(_deferred_recover_job_ids=tuple(jobs), _closed=False, _closing=False,
        jobs=SimpleNamespace(retained_job=jobs.get,
            reconcile_completed=lambda jid, **kw: reconciled.append((jid, kw['valid']))),
        _try_cached_recover_done=lambda _job: False, _load=lambda *_args: object(),
        _verified_result=verify, _invalidate_ugoira_cache=lambda _job: None,
        _record_ugoira_cache_done=lambda *_args: None, flush_verify_cache=lambda: None)
    owner._recover_one_job = lambda job, checkpoint: ManagedUgoiraJobs._recover_one_job(owner, job, checkpoint)
    async def refresh(*, priority_limit):
        return (), ()
    services = SimpleNamespace(closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
                               refresh_library_snapshot_startup=refresh)
    startup = NativeMediaStartup(yield_seconds=0)
    startup.background_steps.append(lambda: ManagedUgoiraJobs._background_recover_steps(owner))
    startup.start(services)
    await startup.drain(include_background=True)
    assert reconciled == [('bad', False), ('good', True)]
    assert startup.ready and startup.background_done and not startup.failed


def test_unreadable_count_is_pending_until_verification_finishes():
    startup = SimpleNamespace(background_done=False, failed=False)
    unreadable = (downloads.UnreadableManagedWork('1', 'ページ欠損', 'receipt'),)
    services = SimpleNamespace(media_startup=startup, _managed_unreadable_works=unreadable)
    pending = ApplicationServices.managed_unreadable_notice(services)
    assert '確認中' in pending and '1件' not in pending
    startup.background_done = True
    assert '1件' in ApplicationServices.managed_unreadable_notice(services)


def test_partial_catalog_does_not_emit_a_final_corruption_count():
    messages = []
    startup = SimpleNamespace(background_done=False, failed=False)
    unreadable = (downloads.UnreadableManagedWork('1', 'ページ欠損', 'receipt'),)
    catalog = SimpleNamespace(receipts=(), snapshot=object(), _writer=object(), unreadable_works=unreadable)
    services = SimpleNamespace(media_startup=startup, images=SimpleNamespace(publish=lambda *_: None),
        _managed_library_snapshot=object(), _backup_works=None,
        _remote_images=lambda *_args, **_kwargs: None, _legacy_preview_images=lambda *_args, **_kwargs: None,
        _last_logged_unreadable_works=(), shared_log=SimpleNamespace(
            append=lambda text, **kwargs: messages.append((text, kwargs))),
        discovery=None, local_tag_view=None, closing=False,
        schedule_unread_initialization=lambda: None)
    services.managed_unreadable_notice = lambda: ApplicationServices.managed_unreadable_notice(services)
    services._log_managed_unreadable = lambda: ApplicationServices._log_managed_unreadable(services)
    ApplicationServices._publish_managed_library(services, object(), catalog, (), legacy_snapshot=None,
        legacy_local=(), records=(), prepared=(catalog, None))
    assert messages == []
    startup.background_done = True
    services._log_managed_unreadable()
    assert len(messages) == 1 and '1件' in messages[0][0]


@pytest.mark.asyncio
async def test_background_completion_publishes_full_snapshot_even_without_corruption():
    calls = []
    async def priority(*, priority_limit):
        return (), ('deferred',)
    async def full_refresh():
        calls.append('full')
    services = SimpleNamespace(closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
        refresh_library_snapshot_startup=priority, refresh_library_snapshot=full_refresh,
        verify_managed_works_chunk=lambda *_args, **_kwargs: (1, (), False))
    startup = NativeMediaStartup(yield_seconds=0)
    startup.start(services)
    await startup.drain(include_background=True)
    assert calls == ['full'] and startup.background_done


@pytest.mark.asyncio
async def test_shell_reports_background_failure_and_disables_dependent_navigation():
    from pixivvault_nicegui.ui.shell import DemoShell
    class Control:
        is_deleted = False
        enabled = True
        text = ''
        def set_text(self, text): self.text = text
        def enable(self): self.enabled = True
        def disable(self): self.enabled = False
        def set_enabled(self, value): self.enabled = value
        def delete(self): self.is_deleted = True
    class Startup:
        ready, failed, background_done = True, False, False
        background_cancelled = False
        def start(self, _services): pass
        async def drain(self, *, include_background=False):
            if include_background:
                self.ready, self.failed = False, True
    startup, notice, history, automation_button = Startup(), Control(), Control(), Control()
    library, download = Control(), Control()
    shown, closed = [], []
    shell = SimpleNamespace(closed=False, services=SimpleNamespace(closing=False), _startup=startup,
        _startup_notice=notice, _startup_preferences_view=None, _startup_bookmarks_host=None,
        _deferred_startup_tab=None, _cookie_help=Control(), _cookie_banner_text=lambda: '',
        root=nullcontext(), _build_view_history=lambda: None, view_history_button=history,
        _preferences_available=lambda: True, automation=SimpleNamespace(button=automation_button,
            settings_button=Control(), show_hint=lambda: None,
            dialog=SimpleNamespace(close=lambda: closed.append('automation'))),
        view_history=SimpleNamespace(forget_resume=lambda: closed.append('forget'),
                                     viewer=SimpleNamespace(close_viewer=lambda **_kwargs: closed.append('viewer')),
                                     dialog=SimpleNamespace(close=lambda: closed.append('history'))),
        buttons={'library': library, 'download': download}, job_views={}, active_tab='library',
        _tab_available=lambda key: startup.ready or key == 'download',
        _show_startup_tab=lambda key: shown.append(key))
    shell._watch_startup_background = lambda: DemoShell._watch_startup_background(shell)
    await DemoShell._finish_startup(shell)
    assert not notice.is_deleted and '確認できませんでした' in notice.text
    assert not library.enabled and not history.enabled and not automation_button.enabled
    assert shell.automation.settings_button.enabled
    assert shown == ['download']
    assert closed == ['forget', 'viewer', 'history', 'automation']


@pytest.mark.asyncio
@pytest.mark.parametrize('stale', (False, True))
async def test_shell_keeps_pending_notice_until_background_finishes(stale):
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
    reloads = []
    shell = SimpleNamespace(closed=False, services=SimpleNamespace(
            closing=False, preferences=object(), preference_consumers=lambda: (), media_startup=startup,
            _explicit_save_views=(SimpleNamespace(explicit_save_refreshed=lambda: reloads.append(
                {'preserve': True, 'after_viewer': True})),)),
        _startup=startup, _settings_generation=lambda: generation if startup.background_done else None,
        _startup_notice=notice, _startup_preferences_view=SimpleNamespace(opened=True,
            sync_startup_editing=lambda token, **options: reason.set_text(
                '保存作品の確認が終わりました' if token is generation else options['reason'])),
        _startup_bookmarks_host=None, _deferred_startup_tab=None, _cookie_help=Control(),
        _cookie_banner_text=lambda: '', root=nullcontext(), _build_view_history=lambda: None,
        view_history_button=Control(), _preferences_available=lambda: False,
        automation=SimpleNamespace(button=Control(), settings_button=Control(), show_hint=lambda: None),
        buttons={}, job_views={}, active_tab='download', _tab_available=lambda _key: True,
        library=SimpleNamespace(active=True, reload=lambda **kwargs: reloads.append(kwargs)))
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
