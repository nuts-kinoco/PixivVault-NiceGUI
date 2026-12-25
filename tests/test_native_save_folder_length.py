import os

import pytest

from pixivvault_nicegui.native_profile import (
    NativeProfileError, NativeProfileStore, native_kwargs,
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
