"""Rev23 regression checks for extension author saves and browse/save-diff separation."""
import json
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.author_download import Difference
from pixivvault_nicegui.author_media import AuthorMediaCandidate, AuthorMediaService
from pixivvault_nicegui.extension_application import ExtensionApplication
from pixivvault_nicegui.pixiv_read_client import DestinationRejected, InvalidPayload
from test_pvrows_author_media_20261226 import MASK, UID, entry, reader


def _make_extension_app(candidates):
    enqueued = []
    progress = []
    app = object.__new__(ExtensionApplication)
    app.services = SimpleNamespace(
        author_media_preview=lambda author_id, new_only=False: tuple(candidates),
        enqueue_author_media=lambda candidate, operation, origin='id': (
            enqueued.append((candidate.key, operation, origin))
            or (SimpleNamespace(job_id='child-' + candidate.key), True, 'fp')
        ),
    )

    def await_child(_job, key, accept, _context):
        accept('0' * 32)

    app._await_child = await_child
    job = SimpleNamespace(
        job_id='ext-job',
        target_id=json.dumps({'type': 'user', 'user_id': UID, 'new_only': False}),
    )
    context = SimpleNamespace(
        checkpoint=lambda: None,
        progress=lambda done, total: progress.append((done, total)),
    )
    return app, job, context, enqueued, progress


def test_extension_author_ignores_unavailable_unknown_and_saves_only_eligible():
    candidates = (
        AuthorMediaCandidate('illustration', '101', UID, '2026-01-01T00:00:00+09:00', 1, 'ok', Difference.NEW),
        AuthorMediaCandidate('illustration', '102', UID, '', 1, '102', Difference.UNKNOWN, unavailable=True),
        AuthorMediaCandidate('novel', '103', UID, '', 1, '103', Difference.UNKNOWN, 'EPUB', unavailable=True),
        AuthorMediaCandidate('illustration', '104', UID, '2026-01-01T00:00:00+09:00', 1, 'done', Difference.SKIPPED),
    )
    app, job, context, enqueued, progress = _make_extension_app(candidates)
    result = app._run_command(job, context)
    assert 'completed' in result
    assert [key for key, _, _ in enqueued] == ['101']
    assert progress == [(1, 1)]


def test_extension_author_still_aborts_on_available_unknown():
    candidates = (
        AuthorMediaCandidate('illustration', '101', UID, '2026-01-01T00:00:00+09:00', 1, 'ok', Difference.NEW),
        AuthorMediaCandidate('illustration', '102', UID, '', 1, '102', Difference.UNKNOWN, unavailable=True),
        AuthorMediaCandidate('illustration', '105', UID, '', 1, 'missing-date', Difference.UNKNOWN, unavailable=False),
    )
    app, job, context, enqueued, _ = _make_extension_app(candidates)
    with pytest.raises(RuntimeError, match='author inventory incomplete'):
        app._run_command(job, context)
    assert enqueued == []


def test_extension_author_never_enqueues_unavailable_candidate_even_if_marked_eligible():
    candidates = (
        AuthorMediaCandidate('illustration', '101', UID, '2026-01-01T00:00:00+09:00', 1, 'ok', Difference.NEW),
        SimpleNamespace(key='106', difference=Difference.NEW, eligible=True, unavailable=True),
    )
    app, job, context, enqueued, progress = _make_extension_app(candidates)
    app._run_command(job, context)
    assert [key for key, _, _ in enqueued] == ['101']
    assert progress == [(1, 1)]


@pytest.mark.parametrize('bad_row,expected', [
    (entry('12', userId=UID, url='file:///private', isMasked=True), DestinationRejected),
    (entry('12', userId=UID, url=MASK, isMasked=True), DestinationRejected),
    ({k: v for k, v in entry('12', isMasked=True).items() if k != 'userId'}, InvalidPayload),
    (entry('12', userId=0, isDeleted=True), InvalidPayload),
])
def test_author_browse_unavailable_rejects_bad_url_and_missing_user_id(bad_row, expected):
    client = reader([entry('11'), bad_row])
    with pytest.raises(expected):
        client.get_user_works(UID)


@pytest.mark.parametrize('owner', (0, None))
def test_save_diff_new_only_keeps_unavailable_with_missing_owner_and_placeholder_url(owner):
    unavailable = entry('12', title='-----', userName='-----', url=MASK, userId=owner, isDeleted=True)
    if owner is None:
        unavailable.pop('userId')
    client = reader([entry('11'), unavailable])
    client.verify_identity = lambda: '55'
    client._verified_identity = '55'
    service = object.__new__(AuthorMediaService)
    service.closed = False
    service.services = SimpleNamespace(
        closing=False,
        live_client=client,
        managed_downloads=SimpleNamespace(author_storage=None, verified_saved_receipt=lambda wid: None),
        ugoira=None,
        novel_jobs=None,
    )
    service.reconcile = lambda **_: None
    service._proof = lambda *args: None

    listing = service.preview_owned(UID, 'illust', new_only=True)
    by_id = {c.work_id: c for c in listing.rows}
    assert set(by_id) == {'11', '12'}
    assert by_id['11'].difference is Difference.NEW and by_id['11'].eligible is True
    assert by_id['12'].difference is Difference.UNKNOWN and by_id['12'].unavailable is True
    assert by_id['12'].eligible is False

    # Same payload must still be rejected on the browse path (keep_unavailable=False).
    with pytest.raises((InvalidPayload, DestinationRejected)):
        client.get_user_works(UID)


def test_keep_unavailable_rejects_bool_owner():
    bad = entry('12', userId=False, isMasked=True)
    with pytest.raises(InvalidPayload):
        reader([entry('11'), bad]).get_author_artworks_with_unavailable(UID)
