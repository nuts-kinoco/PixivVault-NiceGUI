"""Shutdown during save selection must not reopen the old dispatch owner."""
import asyncio
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import native_queue_handoff as handoff
from pixivvault_nicegui.native_profile import NativeProfileSnapshot
from pixivvault_nicegui.native_profile_activation import NativeProfileActivation, _APP_KEY


@pytest.mark.parametrize("phase", ["waiting", "preflight", "close_failure", "normal_rollback"])
def test_folder_owner_stays_fenced_until_normal_shutdown(phase, monkeypatch):
    async def scenario():
        observations = []
        frozen = False
        batch_held = False
        ready_seen = asyncio.Event()
        preflight_seen, proceed = asyncio.Event(), asyncio.Event()
        shutdown_seen = asyncio.Event()
        root = Path("S:/rev26-isolated-test/profile")
        old_path, new_path = root.parent / "first", root.parent / "next"
        original = NativeProfileSnapshot(1, save_parent=old_path, cookie_file=root.parent / "synthetic")
        saved = original
        jobs = SimpleNamespace()
        old_owner, old_job = object(), SimpleNamespace(job_id="old-active", attempt=1)
        due = SimpleNamespace(job_id="old-queued")

        class Batch:
            @contextmanager
            def reserve_idle_for_profile(self):
                nonlocal batch_held
                batch_held = True
                try:
                    yield True
                finally:
                    observations.append(("batch_release", previous.closed))
                    batch_held = False

        class Tray:
            def hold_jobs_for_folder_switch(self, *, queued_owner):
                nonlocal frozen
                assert queued_owner is jobs
                frozen = True
                return (old_owner,), (old_owner, old_job), (due,)

            def release_idle_jobs(self, owners):
                nonlocal frozen
                assert owners == (old_owner,)
                observations.append(("thaw", previous.closed))
                frozen = False

            def folder_switch_ready(self, owners):
                assert owners == (old_owner,)
                ready_seen.set()
                return None if phase == "normal_rollback" else False

        class Bind:
            _closed = False
            _applying_profile = False
            pending_save_snapshot = None
            auth_status = SimpleNamespace(status=SimpleNamespace(ok=True, user_id="test-account"))
            store = SimpleNamespace(root=root, snapshot=lambda: saved)

            async def drain_profile_checks(self):
                observations.append(("checks", frozen))

            def set_profile_notice(self, *args, **kwargs):
                pass

            def close(self):
                self._closed = True

        class Services:
            batch_runs = Batch()
            tray = Tray()
            closed = closing = False
            static_jobs = jobs

            def begin_vault_shutdown(self):
                shutdown_seen.set()

            async def drain_startup_discovery(self):
                observations.append(("drain", frozen, batch_held))
                if not frozen:
                    observations.append(("old_dispatch",))

            def close(self):
                observations.append(("close", frozen, batch_held, saved))
                if phase == "close_failure":
                    raise RuntimeError("owned worker still draining")
                self.closed = True

            def capture_native_folder_queue(self, queued):
                assert queued == (due,)
                return queued, ("record",)

        previous = Services()
        previous.jobs = jobs
        jobs.seal_forwarded_jobs = lambda rows: observations.append(("seal", rows))
        jobs.unseal_forwarded_jobs = lambda rows: observations.append(("unseal", rows))
        binding = Bind()
        activation = NativeProfileActivation(SimpleNamespace(state=SimpleNamespace(**{_APP_KEY: previous})), binding, {})

        def preflight(*_):
            if phase == "preflight":
                loop.call_soon_threadsafe(preflight_seen.set)
                assert asyncio.run_coroutine_threadsafe(proceed.wait(), loop).result(5)

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(activation, "_preflight_save_folder", preflight)
        monkeypatch.setattr(activation, "_reload_shells", lambda *_: None)
        monkeypatch.setattr(handoff, "create", lambda *_: "handoff-test")
        monkeypatch.setattr(handoff, "mark", lambda *_: None)

        def persist(**changes):
            nonlocal saved
            saved = replace(original, revision=2, save_parent=new_path, **changes)
            return saved

        async def rollback(_original, _saved, _previous, *, queued_restored):
            nonlocal saved
            observations.append(("rollback", queued_restored))
            saved = original
            return "rolled_back"

        monkeypatch.setattr(activation, "_rollback_pending_folder", rollback)

        requested = asyncio.create_task(activation.save_folder(persist, destination=new_path))
        if phase == "preflight":
            await asyncio.wait_for(preflight_seen.wait(), 5)
            closing = asyncio.create_task(activation.shutdown())
            await asyncio.wait_for(shutdown_seen.wait(), 5)
            proceed.set()
            assert await requested == "closed"
            await closing
        else:
            assert await requested == "folder_pending"
            await asyncio.wait_for(ready_seen.wait(), 5)
            if phase == "normal_rollback":
                await asyncio.wait_for(activation._folder_switch_task, 5)
                assert not frozen and not batch_held
                assert [x[0] for x in observations] == ["seal", "unseal", "rollback", "thaw", "batch_release"]
                assert saved == original
                return
            if phase == "close_failure":
                with pytest.raises(RuntimeError, match="owned worker still draining"):
                    await asyncio.wait_for(activation.shutdown(), 5)
            else:
                await asyncio.wait_for(activation.shutdown(), 5)

        assert not any(x[0] in {"unseal", "rollback", "thaw", "old_dispatch"} for x in observations), observations
        assert [x[1:3] for x in observations if x[0] in {"drain", "close"}] == [(True, True), (True, True)]
        assert frozen
        assert batch_held == (phase == "close_failure")
        if phase == "preflight":
            assert saved == original
        else:
            assert saved.save_parent == new_path
            assert saved.queued_save_handoff == "handoff-test"
            assert saved.previous_save_writer.parent == old_path
            assert saved.previous_save_writer.job_id == old_job.job_id

    asyncio.run(scenario())