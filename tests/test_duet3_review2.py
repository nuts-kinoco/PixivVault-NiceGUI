"""Second review of the third round: challenge markers, ordinary errors, old media gates."""
import time

import pytest

from pixivvault_nicegui.fs_paths import native_io_path
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_stop_migration_binding import verified_media
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected

from test_accept_duet3_20261225 import (Clock, Installed, auto_sends, old_files, patch_clocks,
                                        screen, ok_reply, untouched)
from test_duet2_wire import READS, retry_policy, session


CHALLENGE = '/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1'
LOADERS = {
    'write': r'document.write("<script src=\"%s\"><\/script>")',
    'writeln': "document.writeln('<script src=\"%s\"></sc'+'ript>')",
    'attribute': "var a=document.createElement('script');a.setAttribute('src','%s')",
    'template': "var a=document.createElement('script');a.src=`%s?ray=1`",
    'escaped-slash': r'var a={};a.src="%s"',
}
ORDINARY = {
    'jsd': "(function(){function c(){if(document.body){var s=document.createElement('script');"
           "s.src='/cdn-cgi/challenge-platform/scripts/jsd/main.js';document.body.appendChild(s)}}"
           "document.addEventListener('DOMContentLoaded',c)})()",
    'cf-translation': 'window._cf_translation={}',
    'inline': 'console.log(1)',
}


def page(script):
    return ('<html><body><script>%s</script></body></html>' % script).encode()


@pytest.mark.parametrize('loader', LOADERS)
@pytest.mark.parametrize('route', ['home', 'api'])
@pytest.mark.parametrize('status', [200, 503])
def test_challenge_loader_stops_after_one_send(tmp_path, monkeypatch, status, route, loader):
    url = CHALLENGE.replace('/', r'\/') if loader == 'escaped-slash' else CHALLENGE

    def reply(path):
        return status, 'text/html', page(LOADERS[loader] % url), {}

    with session(tmp_path, monkeypatch, reply, verified=route != 'home') as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        with pytest.raises(ManagedNetworkStopped):
            if route == 'home':
                reader.require_identity()
            else:
                reader._get(*READS[route], deadline=time.monotonic() + 120)
        assert shared.snapshot().status_code == 403 and len(paths) == 1


@pytest.mark.parametrize('body', [page(value) for value in ORDINARY.values()]
                         + [b'<html><script src="/_next/static/app.js"></script>Error</html>'],
                         ids=[*ORDINARY, 'own-asset'])
@pytest.mark.parametrize('status', [404, 500, 502, 503])
def test_ordinary_home_error_is_not_held(tmp_path, monkeypatch, status, body):
    def reply(path):
        return status, 'text/html', body, {}

    with session(tmp_path, monkeypatch, reply, verified=False) as (reader, local, shared, paths, _):
        policy = retry_policy(3)
        reader.set_retry_policy(policy)
        with pytest.raises(HTTPStatusRejected):
            reader.require_identity()
        policy.require_new_send_open()
        local.require_allowed()
        shared.require_allowed()


@pytest.mark.parametrize('kind', ['images', 'novel', 'ugoira'])
@pytest.mark.parametrize('status', [None, 403])
def test_old_media_gate_does_not_block_startup(tmp_path, monkeypatch, status, kind):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Installed(tmp_path)
    gates = {name: profile.folder(name) for name in ('images', 'novel', 'ugoira')}
    if status:
        gates[kind].trip(status)
    before = old_files(profile)
    if status:
        profile.start_with_screen()
        seen = screen(profile, monkeypatch, ok_reply, clock)
        assert seen['auth'] and seen['result'].ok, seen
    assert profile.start(), repr(profile.refusal)
    # The services pass their own roots; the ugoira one carries the long path prefix.
    for gate in gates.values():
        assert verified_media(profile.local, native_io_path(gate.path.parent.resolve()))
    assert auto_sends(profile, monkeypatch, clock) == (1, True)
    assert untouched(profile, before)
