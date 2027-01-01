"""A durable STOP write failure is not itself evidence about the account."""

import pytest

from pixivvault_nicegui.account_scope import AccountMismatch, AccountScope
from pixivvault_nicegui.job_service import JobCancelled
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain
from test_uc050_single_work_403 import DENIED, session


@pytest.mark.parametrize('status,cdn', [(401, False), (403, False), (429, False), (403, True)])
def test_failed_shared_commit_revokes_only_authenticated_rejection(tmp_path, monkeypatch, status, cdn):
    with session(tmp_path, monkeypatch, lambda _: (status, 'application/json', DENIED, {})) as (
            reader, local, shared, paths, _):
        if status == 429:
            reader.set_retry_policy(None)  # Single GET: 429 also takes the durable STOP path.
        proof = AccountScope('55', reader)
        error = ManagedNetworkGateStorageError('synthetic commit failure')

        def fail_commit(observed):
            assert observed == status
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(shared, '_trip_locked', fail_commit)
            with pytest.raises(ManagedNetworkGateStorageError) as caught:
                if cdn:
                    reader.get_image_bytes('https://i.pximg.net/img-original/img/2026/12/11/01/02/03/124_p0.png')
                else:
                    reader.get_artwork_original_pages('123')
        assert caught.value is error and error.authority == 'shared'
        assert local.snapshot().status_code == status
        with pytest.raises(SharedGetOutcomeUncertain):
            shared.snapshot()
        if cdn or status == 429:
            proof.verify_observed()
        else:
            assert reader._auth_epoch == proof.epoch + 1
            assert reader._verified_identity is None
            with pytest.raises(AccountMismatch):
                proof.verify_observed()
        with pytest.raises(ManagedNetworkStopped) as blocked:
            reader.get_artwork_original_pages('124')
        assert blocked.value.status_code == status
        assert len(paths) == 1


@pytest.mark.parametrize('failure', [ManagedNetworkGateStorageError, JobCancelled])
def test_pre_send_failure_does_not_revoke_identity(tmp_path, monkeypatch, failure):
    with session(tmp_path, monkeypatch, lambda _: pytest.fail('unexpected GET')) as (
            reader, local, shared, paths, _):
        proof = AccountScope('55', reader)

        def refuse(*, recoverable_read=False):
            assert recoverable_read is True
            raise failure('synthetic refusal before dispatch')

        monkeypatch.setattr(shared, '_begin_inflight', refuse)
        with pytest.raises(failure):
            reader.get_artwork_original_pages('123')
        proof.verify_observed()
        assert paths == []
        assert not shared.inflight_path.exists()
        assert not local.snapshot().blocked and not shared.snapshot().blocked
