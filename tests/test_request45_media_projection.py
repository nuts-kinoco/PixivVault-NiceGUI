"""F-DL-06 persists and verifies the author's actual substituted media."""

from hashlib import sha256
from io import BytesIO
import json
from urllib.parse import urlsplit
from zipfile import ZipFile

from PIL import Image
import pytest

from pixivvault_nicegui.ugoira_mp4 import UgoiraMp4Error
from test_legacy_failed_retry_parity import isolated_service
from test_u11_zip_contract import settled


@pytest.mark.parametrize('first_gif', [False, True], ids=['fresh', 'deduplicated-gif'])
def test_f_dl_06_both_and_mp4_fallback_in_author_batch(tmp_path, monkeypatch, first_gif):
    services, reader_wire, _, _ = isolated_service(tmp_path, [])
    reader = services.live_client

    def revision_wire(request, *args):
        raw = reader_wire(request, *args)
        if urlsplit(request.full_url).path in ('/ajax/illust/123', '/ajax/novel/301'):
            packet = json.loads(raw)
            packet['body']['updateDate'] = '2026-11-27'
            return json.dumps(packet).encode()
        return raw

    monkeypatch.setattr(reader._transport.transport, 'transport', revision_wire)

    def unavailable(*args, **kwargs):
        raise UgoiraMp4Error(failures={'opencv': 'unavailable', 'imageio': 'unavailable'})

    monkeypatch.setattr('pixivvault_nicegui.ugoira_mp4.render_mp4', unavailable)
    monkeypatch.setattr(reader, 'get_author_artworks_complete', lambda _: (
        dict(id='123', user_id='91', type=2, page_count=1, title='Artwork 123', update_date='2026-11-27'),))
    monkeypatch.setattr(reader, 'get_author_novel_ids', lambda _: ('301',))
    monkeypatch.setattr(reader, 'get_artwork_update_revision', lambda wid, aid: dict(
        work_id=wid, author_id=aid, illustration_type=2, page_count=1, update_date='2026-11-27'))
    try:
        if first_gif:
            owner = services.ugoira
            gif = owner.enqueue_selection(owner.preview('123', '91', 'gif'), 'existing-gif')
            with owner.jobs._condition:
                assert owner.jobs._condition.wait_for(
                    lambda: owner.jobs.retained_job(gif.job_id).state == 'done', timeout=15)
        settings = services.preferences.snapshot()
        services.preferences.update({'novel_save_format': 'both', 'ugoira_save_format': 'mp4'},
                                    expected_revision=settings.revision)
        services.configure_save_exports(tmp_path / 'exports', '99')
        engine = services.enable_batch_runs(tmp_path / 'runs')
        handle = services.start_batch_run(('91',), account_id='99', target_type='both')
        assert engine.join(25, handle=handle)
        assert engine.ledger.run(handle.run_id).state == 'done'
        assert {item.work_key: item.state for item in engine.ledger.items(handle.run_id)} == {
            'novel:301': 'done', 'ugoira:123': 'done'}
        services.save_exports.scan_authors('91')
        exports = services.save_exports
        jobs = [job for job in settled(exports) if job.kind == 'author-projection']
        manifests = {}
        for job in jobs:
            assert job.state == 'done', job.error_code
            value = json.loads((exports.root / job.result).read_bytes())
            manifests[value['source']['media']] = value
        assert set(manifests) == {'ugoira', 'novel'}, exports.status_messages()
        fallback = services.ugoira.current('123', 'mp4')
        assert fallback['actual_output'] == 'gif'
        assert ('gif_receipt' in fallback) == first_gif
        manifest = manifests['ugoira']
        assert manifest['source']['format'] == 'mp4'
        assert manifest['source']['accepted_proof'] == fallback['proof']
        assert manifest['source']['sha256'] == fallback['proof']['sha256']
        for row in manifest['files']:
            path = exports.projection.root / row['path']
            assert path.suffix == '.gif' and 'Synthetic(91)' in path.parts
            data = path.read_bytes()
            assert sha256(data).hexdigest() == row['sha256']
            with Image.open(BytesIO(data)) as animation:
                assert animation.n_frames == 3
        files = {path.suffix: path for row in manifests['novel']['files']
                 if (path := exports.projection.root / row['path']).is_file()}
        assert set(files) == {'.epub', '.txt'}
        assert 'Synthetic offline text' in files['.txt'].read_text(encoding='utf-8-sig')
        with ZipFile(files['.epub']) as book:
            assert book.testzip() is None
            assert any(b'Synthetic offline text' in book.read(name) for name in book.namelist())
    finally:
        services.close()


@pytest.fixture
def projected_gif(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from pixivvault_nicegui.bookmark_projection import ugoira_snapshot
    services, _, _, _ = isolated_service(tmp_path, [])
    owner = services.ugoira
    def unavailable(*args, **kwargs):
        raise UgoiraMp4Error(failures={'opencv': 'unavailable', 'imageio': 'unavailable'})
    monkeypatch.setattr('pixivvault_nicegui.ugoira_mp4.render_mp4', unavailable)
    try:
        for fmt in ('gif', 'mp4'):
            job = owner.enqueue_selection(owner.preview('123', '91', fmt), 'negative-' + fmt)
            with owner.jobs._condition:
                assert owner.jobs._condition.wait_for(
                    lambda: owner.jobs.retained_job(job.job_id).state in ('done', 'error'), timeout=15)
            assert owner.jobs.retained_job(job.job_id).state == 'done'
        services.configure_save_exports(tmp_path / 'exports', '99')
        exports = services.save_exports
        source = ugoira_snapshot(services, '123', 'mp4')
        identity = dict(media='ugoira', work_id='123', format='mp4', use_work_folder=False,
                        sha256=source['proof'], author_id='91', mode='link', account='99',
                        output_scope='author')
        context = SimpleNamespace(checkpoint=lambda: None)
        yield services, exports, identity, context, source
    finally:
        services.close()


@pytest.mark.parametrize('same', [True, False], ids=['same-bytes', 'different-bytes'])
def test_f_dl_06_existing_gif_never_overwritten(projected_gif, tmp_path, same):
    from pixivvault_nicegui.bookmark_projection import destinations, export_media
    services, exports, identity, context, source = projected_gif
    relative = destinations(identity, source['title'], source['author'], source['files'][0]['relative'])[0]
    target = exports.projection.root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    before = source['files'][0]['path'].read_bytes() if same else b'existing user data'
    target.write_bytes(before)
    with pytest.raises(ValueError):
        export_media(exports, identity, context, tmp_path / 'manifest.json')
    assert target.read_bytes() == before


@pytest.mark.parametrize('tamper', ['receipt', 'referenced-gif'])
def test_f_dl_06_detects_tampered_fallback(projected_gif, tamper):
    from pixivvault_nicegui.bookmark_projection import ugoira_snapshot
    services, _, _, _, source = projected_gif
    entry = services.ugoira.current('123', 'mp4')
    assert 'gif_receipt' in entry
    path = (services.ugoira.root / entry['proof']['receipt'] if tamper == 'receipt'
            else source['files'][0]['path'])
    path.write_bytes(path.read_bytes() + b'tampered')
    with pytest.raises((ValueError, OSError)):
        ugoira_snapshot(services, '123', 'mp4')


def test_f_dl_06_manifest_failure_retries_without_data_loss(projected_gif, tmp_path, monkeypatch):
    from pixivvault_nicegui import bookmark_projection as projection
    services, exports, identity, context, source = projected_gif
    manifest = exports.root / 'manifest.json'
    relative = projection.destinations(identity, source['title'], source['author'], source['files'][0]['relative'])[0]
    target = exports.projection.root / relative
    expected = source['files'][0]['path'].read_bytes()
    publish = projection.publish_bytes
    def fail_manifest(path, data, check):
        if path == manifest:
            raise OSError('synthetic manifest failure')
        return publish(path, data, check)
    monkeypatch.setattr(projection, 'publish_bytes', fail_manifest)
    with pytest.raises(OSError, match='synthetic manifest failure'):
        projection.export_media(exports, identity, context, manifest)
    assert target.read_bytes() == expected
    assert not manifest.exists()
    monkeypatch.setattr(projection, 'publish_bytes', publish)
    projection.export_media(exports, identity, context, manifest)
    assert target.read_bytes() == expected
    assert json.loads(manifest.read_bytes())['files'][0]['sha256'] == sha256(expected).hexdigest()
