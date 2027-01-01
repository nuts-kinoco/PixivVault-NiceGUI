"""R5 Q1: actual saved novel output names survive read-only fallback and two cuts."""
import asyncio
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import shutil
import sqlite3

from PIL import Image
import pytest

from pixivvault_nicegui import lightweight_backup as backup
from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs, NovelJobIntent, PinnedNovelSource
from pixivvault_nicegui.novel_save_presentation import NovelSavePresentation
from test_rev233_portable_records import app, guide_locations, profile
from test_rev247_live_recovery import settled

FORMATS = {'101': 'TXT', '102': 'EPUB', '103': 'BOTH'}


class OfflineReader:
    """Only the transport is synthetic; PinnedNovelSource builds the real outputs."""
    def __init__(self):
        self.reads = 0

    def require_identity(self):
        return '55'

    def get_novel_payload(self, wid, aid):
        self.reads += 1
        obj = dict(id=wid, userId=aid, title='架空の短編', userName='Synthetic',
                   content='chapter ' + wid)
        if wid == '103':
            obj.update(content=obj['content'] + '[uploadedimage:8]',
                       textEmbeddedImages={'8': {'urls': {'original': 'https://i.pximg.net/103_p0.png'}}},
                       coverUrl='https://i.pximg.net/103_p1.png')
        return obj

    def get_image_bytes(self, url):
        self.reads += 1
        f = BytesIO()
        Image.new('RGB', (3, 3), 'red' if url.endswith('0.png') else 'blue').save(f, 'PNG')
        return f.getvalue()


def native(p):
    from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader

    def no_fetch(request, *args):
        p.calls.append(request.full_url)
        raise AssertionError('retained reading must be offline')

    reader = create_shared_profile_reader(p.scope, p.cred, p.shared.gate, transport=no_fetch,
                                          shared_owner_check=p.shared._check_owner)
    return ApplicationServices(profile_root=p.prof, native_save_parent=p.parent,
        managed_network_stop_scope=p.scope, shared_network_stop_scope=p.shared,
        _startup=NativeMediaStartup(yield_seconds=0), novel_fixture_root=p.roots['novel_download_root'],
        novel_fixture_source=PinnedNovelSource(reader, {}), preferences_root=p.roots['preferences_root'])


def source_works(root, reason):
    reader = OfflineReader()
    source = PinnedNovelSource(reader, {})
    outputs = {}
    with closing(ManagedNovelJobs(root, source)) as owner:
        for wid, fmt in {**FORMATS, **({'104': 'TXT'} if reason == 'missing' else {})}.items():
            job = owner.enqueue(NovelJobIntent(wid, '55', fmt), 'request-' + wid)
            assert settled(owner, job.job_id).state == 'done'
            book = owner.current(wid, fmt)
            folder = (root / 'exports' / book.relative_receipt).parent
            if wid == '104':
                missing = folder
                continue
            if wid == '101' and reason == 'history':
                assert owner.jobs.control(job.job_id, 'delete')
                history_id = job.job_id
            names = {'架空の短編(' + wid + ').' + ext for ext in
                     ({'TXT': ['txt'], 'EPUB': ['epub'], 'BOTH': ['txt', 'epub']}[fmt])}
            if wid == '103':
                names.update({'images/103-8.png', 'images/cover_103.png'})
            assert set(book.output_names) == names
            for name in names:
                file = folder / name
                outputs[file.relative_to(root).as_posix()] = sha256(file.read_bytes()).hexdigest()
    if reason == 'history':
        with closing(sqlite3.connect(root / 'jobs.sqlite3')) as db:
            assert db.execute("UPDATE job_history SET payload='{' WHERE job_id=?", (history_id,)).rowcount == 1
            db.commit()
    else:
        missing.rename(root.parent / 'held-out-novel')
    return outputs, reader, reader.reads


async def recover(service):
    await service.media_startup._recover(service)
    await service.media_startup.drain_background()


def assert_books(service):
    view = NovelSavePresentation(service, library=True)
    entries = {e.work_id: e for e in view.library()}
    assert set(entries) == set(FORMATS)
    for wid, e in entries.items():
        assert 'chapter ' + wid in view.read_saved(e)
        assert len(view.read_images(e)) == (2 if wid == '103' else 0)


def check_archive(saved, payloads):
    assert backup.verify_backup(saved.path) == saved
    unit = saved.path / 'data/jobs/novels'
    for name, digest in payloads.items():
        assert sha256((unit / name).read_bytes()).hexdigest() == digest
    return unit


@pytest.mark.parametrize(('reason', 'authenticated'), [('history', True), ('missing', True), ('history', False)])
def test_pinned_output_names_survive_retained_roundtrip(tmp_path_factory, reason, authenticated, record_property):
    area = tmp_path_factory.mktemp('q1')
    p, q = profile(area / 'src'), profile(area / 'dst', authenticated=authenticated)
    reopen = native if authenticated else app
    root = p.roots['novel_download_root']
    payloads, reader, calls_before = source_works(root, reason)
    assert len(payloads) == 6
    with closing(native(p)) as s:
        assert s._novel_writer_unavailable and s.novel_jobs is None
        asyncio.run(recover(s))
        assert_books(s)
        out = area / 'backup'
        out.mkdir()
        archive = check_archive(s.create_lightweight_backup(out), payloads)
    with closing(reopen(q)) as new:
        dest = guide_locations(new)['data/jobs/novels']
        assert dest == q.roots['novel_download_root']
    shutil.copytree(archive, dest, dirs_exist_ok=True)
    with closing(reopen(q)) as restored:
        assert (restored.novel_jobs is not None) == authenticated
        assert_books(restored)
        out = area / 'next'
        out.mkdir()
        check_archive(restored.create_lightweight_backup(out), payloads)
    assert reader.reads == calls_before and not p.calls and not q.calls
    record_property('restored_works', len(FORMATS))
    record_property('verified_payloads_each_cut', len(payloads))
    record_property('transport_reads_after_seeding', reader.reads - calls_before)
    record_property('next_cut_verified', True)


@pytest.mark.parametrize('name', ['../x(9).epub', 'nested/x(9).txt', r'bad\x(9).txt',
                                  'what?(9).txt', 'images/photo.png', 'images/cover_0.png',
                                  'x(9).zip', 'ordinary.txt'])
def test_retained_body_keeps_writer_name_boundary(name):
    from pixivvault_nicegui.backup_retained_novels import is_retained_body_path
    prefix = 'data/jobs/novels/exports/outputs/novel-9-' + 'a' * 32 + '/'
    assert not is_retained_body_path(prefix + name)


def test_data_path_exception_is_scoped_and_requires_attribution(tmp_path):
    from pixivvault_nicegui.backup_retained_novels import verify_bodies
    prefix = 'data/jobs/novels/exports/outputs/novel-9-' + 'a' * 32 + '/'
    for name in ('work(9).epub', 'images/9-8.png', 'images/cover_9.png'):
        path = prefix + name
        assert backup._validate_relpath(path) == path
        with pytest.raises(ValueError, match='unattributed'):
            verify_bodies(tmp_path, [{'path': path, 'sha256': '0' * 64}])
        with pytest.raises(backup.LightweightBackupError):
            backup._validate_relpath('data/jobs/novels/' + name)
