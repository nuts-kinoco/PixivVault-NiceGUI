import os

import pytest

from pixivvault_nicegui.native_profile import (
    ROOT_NAMES, STORAGE_FOLDER, NativeProfileError, NativeProfileStore, native_kwargs,
)


def _folder_of_length(root, length):
    folder = root / ('s' * (length - len(str(root)) - 1))
    assert len(str(folder)) == length
    folder.mkdir()
    return folder


@pytest.mark.skipif(os.name != 'nt', reason='ordinary Windows path length')
@pytest.mark.parametrize('length', [150, 210, 240])
def test_save_folder_length_keeps_existing_native_profile(tmp_path, length):
    current = tmp_path / 'current'
    current.mkdir()
    candidate = _folder_of_length(tmp_path, length)
    profile = tmp_path / 'profile'
    store = NativeProfileStore(profile)
    try:
        previous = store.update(save_parent=current, expected_revision=0)
        before = store.path.read_bytes()
        if length == 150:
            saved = store.update(save_parent=candidate, expected_revision=previous.revision)
            assert saved.save_parent == candidate
        else:
            with pytest.raises(NativeProfileError, match='保存先のパスが長すぎます'):
                store.update(save_parent=candidate, expected_revision=previous.revision)
            assert store.snapshot() == previous
            assert store.path.read_bytes() == before
        assert list(candidate.iterdir()) == []
    finally:
        store.close()

    reopened = NativeProfileStore(profile)
    try:
        snapshot = reopened.snapshot()
        expected = candidate if length == 150 else current
        assert snapshot.save_parent == expected
        assert native_kwargs(snapshot, profile)['preferences_root'].is_relative_to(expected)
    finally:
        reopened.close()



@pytest.mark.skipif(os.name != 'nt', reason='ordinary Windows path length')
def test_native_folder_change_rejects_before_storage_preparation(tmp_path):
    from types import SimpleNamespace

    from pixivvault_nicegui.native_profile import folder_error_message
    from pixivvault_nicegui.native_profile_activation import (
        NativeProfileActivation, _folder_rejection,
    )
    from pixivvault_nicegui.native_storage_move import StorageMoveError

    current = tmp_path / 'current'
    current.mkdir()
    candidate = _folder_of_length(tmp_path, 210)
    store = NativeProfileStore(tmp_path / 'profile')
    try:
        previous = store.update(save_parent=current, expected_revision=0)
        # No stop owner or app is wired: rejection must happen before
        # consulting storage owners, provisioning a new target or copying.
        activation = NativeProfileActivation(None, SimpleNamespace(store=store), None)
        with pytest.raises(NativeProfileError, match='保存先のパスが長すぎます') as rejected:
            activation._preflight_save_folder(previous, candidate)
        assert '元の保存先は変更していません' in folder_error_message(_folder_rejection(rejected.value))
        with pytest.raises(StorageMoveError, match='保存先のパスが長すぎます'):
            activation._preflight_storage_move(previous, candidate)
        assert store.snapshot() == previous
        assert list(candidate.iterdir()) == []
    finally:
        store.close()


@pytest.mark.skipif(os.name != 'nt', reason='ordinary Windows path length')
@pytest.mark.parametrize('length, accepted', [(156, True), (157, False), (175, False)])
def test_save_folder_limit_covers_the_longest_internal_file(tmp_path, length, accepted):
    current = tmp_path / 'current'
    current.mkdir()
    candidate = _folder_of_length(tmp_path, length)
    store = NativeProfileStore(tmp_path / 'profile')
    try:
        previous = store.update(save_parent=current, expected_revision=0)
        if not accepted:
            with pytest.raises(NativeProfileError, match='保存先のパスが長すぎます'):
                store.update(save_parent=candidate, expected_revision=previous.revision)
            assert store.snapshot() == previous
            # An interrupted switch can still go back to where it started.
            assert store.update(save_parent=candidate, expected_revision=previous.revision,
                                _returning_to_source=True).save_parent == candidate
            return
        saved = store.update(save_parent=candidate, expected_revision=previous.revision)
        base = saved.save_parent / STORAGE_FOLDER
        cache = base / ROOT_NAMES['image_cache_root'] / ('f' * 64 + '.cache')
        vault = (base / ROOT_NAMES['external_vault_root'] / 'generations' / ('f' * 32)
                 / 'known-result-origin.enc')
        assert max(len(str(cache)), len(str(vault))) <= 259
    finally:
        store.close()


def test_deep_install_offers_a_default_folder_that_setup_accepts(tmp_path):
    from pixivvault_nicegui.native_profile import default_save_parent, validate_new_save_parent_length
    from pixivvault_nicegui.native_startup import native_default_save_parent

    profile = tmp_path / 'p'
    deep = tmp_path / ('a' * max(1, 170 - len(str(tmp_path))))
    deep.mkdir()
    chosen = native_default_save_parent(profile, deep)
    validate_new_save_parent_length(chosen)
    assert chosen == default_save_parent(profile)
    shallow = tmp_path / 's'
    shallow.mkdir()
    assert native_default_save_parent(profile, shallow) == shallow / 'Images'
