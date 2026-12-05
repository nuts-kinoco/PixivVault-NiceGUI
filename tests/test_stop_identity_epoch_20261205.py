
import time

import pytest

from pixivvault_nicegui.account_scope import AccountMismatch, AccountScope
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from test_fix_notice_round7_20261122 import linked_owners
from test_managed_network_stop_exact_reader import _cookie


@pytest.mark.parametrize('mode', ('exact', 'shared-profile'))
@pytest.mark.parametrize('status,route', ((401, 'author'), (403, 'author'), (403, 'work')))
def test_durable_stop_revokes_only_account_rejections(tmp_path, mode, status, route):
    calls = []

    def reject(request, *_):
        calls.append(request.full_url)
        raise HTTPStatusRejected(status)

    if mode == 'shared-profile':
        scope, owner, cookie = linked_owners(tmp_path)
        gate = owner.gate
        reader = create_shared_profile_reader(scope, cookie, gate, transport=reject,
                                              shared_owner_check=owner._check_owner)
    else:
        gate = ManagedNetworkStopGate(tmp_path / 'generated-gate' / 'gate.sqlite')
        reader = create_exact_managed_read_client(_cookie(tmp_path), gate, transport=reject)

    reader._verified_identity = '55'
    proof = AccountScope('55', reader)
    try:
        request = reader.get_author_novel_ids if route == 'author' else reader.get_artwork_download_record
        with pytest.raises(ManagedNetworkStopped) as error:
            request('91')
        assert error.value.status_code == gate.snapshot().status_code == status
        assert len(calls) == 1
        if route == 'work':
            assert reader.require_identity() == proof.account_id
            proof.verify_observed()
            # An already-latched work 403 does not establish a fresh account-level 403.
            with pytest.raises(ManagedNetworkStopped):
                reader._get('home', 'https://www.pixiv.net/', deadline=time.monotonic() + 5)
            assert len(calls) == 1
            proof.verify_observed()
        else:
            assert reader._verified_identity is None
            assert reader._auth_epoch == proof.epoch + 1
            with pytest.raises(AccountMismatch):
                proof.verify_observed()
    finally:
        reader.close()
