from hashlib import sha256

import pytest

from pixivvault_nicegui import egara_inference, native_startup
from pixivvault_nicegui.bootstrap import parse_args
from pixivvault_nicegui.native_profile import (
    NativeProfileError, NativeProfileSnapshot, NativeProfileStore, native_kwargs,
)


@pytest.fixture
def model(tmp_path, monkeypatch):
    app = tmp_path / 'app'
    path = app / 'models' / 'egara_bb.onnx'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'verified model fixture')
    monkeypatch.setattr(native_startup, '_application_folder', lambda: app)
    monkeypatch.setattr(egara_inference, 'EGARA_BB_SHA256', sha256(path.read_bytes()).hexdigest())
    return path


def launch(tmp_path, selected=None):
    source = tmp_path / 'source'
    source.mkdir()
    reference = source / 'empty'
    reference.touch()
    saved = tmp_path / 'saved'
    saved.mkdir()
    root = tmp_path / 'profile'
    store = NativeProfileStore(root)
    try:
        store.update(expected_revision=0, cookie_file=reference, save_parent=saved,
                     similarity_model_file=selected, similarity_provider='cuda')
    finally:
        store.close()
    config = parse_args(['--native', '--profile-root', str(root), '--check'])
    assert NativeProfileStore.peek(root).similarity_model_file == selected
    return config


def test_verified_default_activates_index_without_persisting_selection(tmp_path, model):
    config = launch(tmp_path)
    assert config.similarity_model_file == model
    assert config.similarity_provider == 'cuda'
    assert config.similarity_index_root == tmp_path / 'saved' / 'PixivVault-NiceGUI' / 'similarity-index'
    assert not config.similarity_index_root.exists()


@pytest.mark.parametrize('contents', [None, b'wrong model'])
def test_missing_or_invalid_default_leaves_index_unset(tmp_path, model, contents):
    if contents is None:
        model.unlink()
    else:
        model.write_bytes(contents)
    config = launch(tmp_path)
    assert config.similarity_model_file is None
    assert config.similarity_index_root is None


def test_explicit_selection_wins(tmp_path, model):
    other = tmp_path / 'chosen' / 'other.onnx'
    other.parent.mkdir()
    other.write_bytes(model.read_bytes())
    assert launch(tmp_path, other).similarity_model_file == other


def test_default_model_directory_is_readonly(tmp_path, model):
    reference = tmp_path / 'source' / 'empty'
    reference.parent.mkdir()
    reference.touch()
    snapshot = NativeProfileSnapshot(0, cookie_file=reference, save_parent=model.parent)
    with pytest.raises(NativeProfileError):
        native_kwargs(snapshot, tmp_path / 'profile')


def test_unconfigured_first_run_does_not_enable_analysis(tmp_path, model):
    assert 'similarity_index_root' not in native_kwargs(NativeProfileSnapshot(0), tmp_path / 'profile')


def test_default_label_does_not_change_draft(model, nicegui_unit_client):
    from nicegui import ui
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView

    view = NativeProfileView(None)
    view.model_value = ui.label()
    view._sync_values()
    assert '既定' in view.model_value.text and str(model) in view.model_value.text
    assert view.draft_model is None
