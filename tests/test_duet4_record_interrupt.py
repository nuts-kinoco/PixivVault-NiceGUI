"""A review record cut off while being written must not leave the STOP unrecoverable."""
import os

import pytest

from pixivvault_nicegui import managed_stop_legacy as legacy
from pixivvault_nicegui.managed_network_stop_shared_scope import open_existing_windows_user_stop
from pixivvault_nicegui.managed_network_stop_startup import open_or_initialize_windows_user_stop
from test_duet3_legacy_paths import old_gate
from test_duet3_stop_recovery import isolated, native, settings

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows stop records')


@pytest.mark.parametrize('cut', ['enrolled', 'resolved'])
def test_interrupted_record_write_can_be_retried_from_the_screen(native, monkeypatch, cut):
    gate = old_gate(native)
    gate.trip(403)
    original = gate.path.read_bytes()
    open_or_initialize_windows_user_stop()
    real, armed, hit = legacy._write_new, [False], []

    def torn(path, data):
        if armed[0] and path.name.startswith('legacy-' + cut + '-'):
            armed[0] = False
            hit.append(path)
            with open(path, 'xb') as stream:  # disk full / killed half way
                stream.write(data[:len(data) // 2])
            raise OSError(28, 'no space left on device')
        return real(path, data)

    monkeypatch.setattr(legacy, '_write_new', torn)

    async def enroll(shell, binding, panels):
        service = binding.create_migration_service()
        if cut == 'enrolled':
            armed[0] = True
            assert service.execute(service.preview(), confirmed=True).status == 'failed'
            assert open_existing_windows_user_stop().gate.snapshot().blocked
            service = binding.create_migration_service()
        result = service.execute(service.preview(), confirmed=True)
        assert result.status == 'completed' and result.stopped

    async def interrupted(shell, binding, panels):
        armed[0] = True
        view = await settings(shell)
        assert not await view.check_auth()
        assert binding.shared_network_stop_scope.gate.snapshot().blocked

    async def confirm(shell, binding, panels):
        assert not panels
        view = await settings(shell)
        assert await view.check_auth(), view.status.text
        assert not binding.shared_network_stop_scope.gate.snapshot().blocked

    async def reopened(shell, binding, panels):
        assert not panels and not binding.shared_network_stop_scope.gate.snapshot().blocked

    native.launch(enroll)
    if cut == 'resolved':
        native.launch(interrupted)
    # A killed process cannot clean up: its half-written temporary file stays behind.
    hit[0].write_bytes(b'{"cut')
    native.launch(confirm)
    native.launch(reopened)
    assert len(hit) == 1
    assert gate.path.read_bytes() == original and gate.snapshot().blocked
