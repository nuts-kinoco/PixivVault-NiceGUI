"""Native download page can take input while its media owners are still fenced."""
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
from test_cookie_auth_status_20261117 import make_binding, verified
from test_w_dl_screen_20261118 import FakeServices, finish


def test_default_model_is_reserved_before_storage_and_verified_before_use(tmp_path, monkeypatch):
    from pixivvault_nicegui import egara_inference, native_startup
    from pixivvault_nicegui.native_profile import NativeProfileSnapshot, native_kwargs, provision_storage

    model = tmp_path / 'app' / 'models' / 'egara_bb.onnx'
    model.parent.mkdir(parents=True)
    model.write_bytes(b'invalid')
    monkeypatch.setattr(native_startup, '_application_folder', lambda: model.parents[1])
    reads = []
    monkeypatch.setattr(egara_inference, '_default_digest', lambda path, _: reads.append(path))
    root, parent, cookie = tmp_path / 'profile', tmp_path / 'save', tmp_path / 'mock' / 'cookie'
    for folder in (root, parent, cookie.parent):
        folder.mkdir()
    cookie.touch()
    snapshot = NativeProfileSnapshot(1, cookie_file=cookie, save_parent=parent)
    planned = native_kwargs(snapshot, root, defer_default_model=True)
    provision_storage(snapshot, root, defer_default_model=True)
    assert planned['similarity_model_file'] == model and not reads
    assert egara_inference.default_model_path() is None and reads == [model]
    assert not planned['similarity_index_root'].exists()


@pytest.mark.parametrize('outcome', ['success', 'damaged', 'closing'])
async def test_header_precedes_recovery_but_consumers_wait(tmp_path, monkeypatch, outcome):
    binding, _ = make_binding(tmp_path, monkeypatch)
    binding.auth_stop_required = True
    startup = NativeMediaStartup()
    release, entered = Event(), Event()
    header = asyncio.Event()
    calls = []

    def recover():
        entered.set()
        assert release.wait(5)
        if outcome == 'damaged':
            raise OSError()

    async def publish():
        calls.append('publish')

    async def followup(account):
        assert startup.ready and account == '777'
        calls.append('followup')

    services = SimpleNamespace(native_profile=binding, closing=False, media_startup=startup,
                               refresh_library_snapshot=publish,
                               start_discovery_initial_load=lambda: calls.append('discovery'))
    binding._shared_event_services = services
    monkeypatch.setattr(binding, '_verify_auth_result', lambda *_: (verified(), ('777', 20)))
    monkeypatch.setattr(binding.followup, 'after_confirmed', followup)
    binding.auth_status.subscribe(lambda status, notice: header.set() if status.ok else None)
    startup.checks.append(recover)
    startup.starts.append(lambda: calls.append('worker'))
    try:
        task = startup.start(services)
        assert startup.start(services) is task
        await asyncio.wait_for(header.wait(), 3)
        assert await asyncio.to_thread(entered.wait, 2)
        assert not calls and not startup.ready
        services.closing = outcome == 'closing'
        release.set()
        await startup.drain()
        await binding.startup_auth_task
        await asyncio.sleep(0)
        assert startup.failed == (outcome == 'damaged')
        assert startup.ready == (outcome == 'success')
        assert calls == (['publish', 'worker', 'followup', 'discovery'] if startup.ready else [])
    finally:
        release.set()
        await startup.drain()
        await binding.drain_profile_checks()
        binding.close()


async def test_local_selection_survives_recovery_without_premature_run(tmp_path):
    services = FakeServices(tmp_path, ())
    services.media_startup = NativeMediaStartup()
    services.counts = {'41': 7}
    client = Client(ui.page('/_startup_selection'))
    try:
        with client:
            view = UnifiedDownloadView(services)
            assert await view.reload()
            view.set_query('41')
            assert view.pick_from_id()
            assert view._rows['41']['count'].text == '—'
            assert not await view.run()
            assert not view.open_details()
            assert not services.batch_run_ledger.runs()
            services.media_startup.ready = True
            view.finish_startup()
            await view._reload_task
            assert view.query == '41' and view.target_ids() == ['41']
            assert view._rows['41']['count'].text == '7'
            assert not view.run_block_reason()
    finally:
        finish(services, client)
