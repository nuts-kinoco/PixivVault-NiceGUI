"""Regression boundaries for the early, metadata-only current-root listing."""
from zipfile import ZipFile

import pytest

from pixivvault_nicegui.local_media_adapter import MediaUnavailable
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.saved_media_guard import MediaVerificationState, UNTRACKED
from test_author_storage_20261219 import open_writer
from test_managed_downloads import png
from test_native_saved_artworks_rev18 import inventory, save, scope_for


@pytest.mark.parametrize('history_available', [True, False])
def test_startup_listing_does_not_replace_managed_history(tmp_path, history_available):
    old, current, unrelated = (tmp_path / x for x in ('old', 'current', 'unrelated'))
    for path in (old, current, unrelated):
        path.mkdir()
    scope = scope_for(tmp_path / 'profile', old, current)
    history_parent = old if history_available else unrelated
    prior = open_writer(old)
    writer = open_writer(current)
    try:
        save(prior, '123')
        prior.close()
        before = inventory(old)
        folder = current / 'Neutral(789)'
        folder.mkdir()
        (folder / 'duplicate(123).png').write_bytes(png())
        (folder / 'independent(124).png').write_bytes(png())
        with ZipFile(current / 'Neutral(789).zip', 'w') as fixture:
            fixture.writestr('invalid(125).png', b'not an image')
        history = NativeSavedArtworks(current, (history_parent,), profile_scope=scope)
        writer._media_verification = MediaVerificationState(initializing=True)
        library, catalog, _, priority, deferred = history.build_startup(writer, priority_limit=0)
        try:
            assert not priority
            assert '123' not in {w.work_id for w in library.works}
            if not history_available:
                assert not library.works and not deferred
                assert history.unavailable_count == 1
                return
            assert deferred == ('123',)
            assert {w.work_id for w in library.works} == {'124', '125'}
            writer._media_verification.finish_initialization()
            assert writer._media_verification.status('image', '124') == UNTRACKED
            assert not catalog.preload_permitted('124', 0)
            # Metadata admits the filename, not its content, even as a thumbnail.
            with pytest.raises(MediaUnavailable):
                catalog.get('125', 0, 'thumb')
            assert history.verify_startup_chunk(deferred) == (1, (), False)
            assert inventory(old) == before
        finally:
            catalog.close()
    finally:
        prior.close()
        writer.close()

def test_listing_character_checks_keep_distinct_filename_and_receipt_ranges():
    from pixivvault_nicegui.author_storage import _CONTROL_FILENAME
    from pixivvault_nicegui.managed_download_catalog import _CONTROL_RECEIPT_TEXT

    for code in (*range(256), 0x3042, 0x1f600):
        text = f'neutral{chr(code)}example'
        assert bool(_CONTROL_FILENAME.search(text)) == (code < 32)
        assert bool(_CONTROL_RECEIPT_TEXT.search(text)) == (code < 32 or code == 127)
