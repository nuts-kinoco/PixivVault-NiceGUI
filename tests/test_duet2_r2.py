"""Duet R2 C1-C7, with generated owners, synthetic responses and no external traffic."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.utils import formatdate
import json
import sqlite3
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import managed_network_stop_gate as gate
from pixivvault_nicegui.acquisition_stop import stop_code
from pixivvault_nicegui.batch_engine import BatchRunEngine, GateClosed, ServicesPort
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.job_failure import job_failure_code, job_failure_text
from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth
from pixivvault_nicegui.managed_network_stop_startup import retry_startup_lock
from pixivvault_nicegui.managed_scheduler import ManagedScheduleRunner
from pixivvault_nicegui.pixiv_read_client import (
    AuthenticationMissing, HTML_LIMIT, HTTPStatusRejected, PixivReadError,
)
from pixivvault_nicegui.pixiv_write_client import PixivWriteClient, pixiv_failure_reason
from pixivvault_nicegui.request_policy import is_pinned_notice
from pixivvault_nicegui.retry_after import retry_after_seconds, shaft_request
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.pixiv_action_request import pixiv_action_failure_message
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from pixivvault_nicegui.verification_page import PREFIX_LIMIT
from test_accept_duet2_20261225 import Clock, JSD, OK_JSON, Profile, get_json, is_stopped, reader_for
from test_captcha_stop import HOME, read
from test_h2_401_recovery import HOME as URL, IDENTITY, recovery  # noqa: F401
from test_shared_get_faults import borrowed_request, owned_post


WIDGET = b'<div class="cf-turnstile" data-sitekey="fixture"></div>'
LOGIN = b'<a href="/en/login?return_to=/">Login</a>'
BOUNDARY = HOME + WIDGET + b' ' * (PREFIX_LIMIT - len(HOME + WIDGET) - 1) + '絵'.encode()


@pytest.mark.parametrize('status,body,extra,expected', [
    (200, HOME + WIDGET + JSD, {}, None),
    (200, BOUNDARY, {}, None),
    (200, WIDGET + LOGIN, {}, AuthenticationMissing),
    (200, WIDGET + b'<script>window.location.href="/en/login";</script>', {}, AuthenticationMissing),
    (200, WIDGET + b'<script>location.replace("https://accounts.pixiv.net/login");</script>',
     {}, AuthenticationMissing),
    (302, b'', {'headers': 'Location: /en/login\r\n'}, AuthenticationMissing),
    (503, BOUNDARY.replace(WIDGET, b' ' * len(WIDGET)), {}, HTTPStatusRejected),
    (500, JSD, {}, HTTPStatusRejected),
    (503, b'<html>unavailable</html>', {}, HTTPStatusRejected),
    (200, WIDGET, {'interrupt': True}, PixivReadError),
    (200, WIDGET, {'length': 40000}, PixivReadError),
], ids=['jsd', 'boundary', 'en', 'js', 'replace', 'redirect', 'error-boundary', '500', '503',
        'interrupted', 'short'])
def test_c1_home_does_not_block(tmp_path, monkeypatch, status, body, extra, expected):
    profile = Profile(tmp_path)

    def reply(path):
        if path == '/':
            return status, 'text/html', body, extra
        return 200, 'application/json', OK_JSON, {}

    with reader_for(profile, monkeypatch, reply, Clock(), verified=False) as (reader, sends):
        if expected is None:
            assert reader.require_identity() == '55'
        else:
            with pytest.raises(expected) as failure:
                reader.require_identity()
            assert not isinstance(failure.value, gate.ManagedNetworkStopped)
        assert not is_stopped(profile)
        reader._verified_identity = '55'
        assert get_json(reader) == {'id': '55'}
        assert sends[-1][1] == '/ajax/illust/124/pages'


@pytest.mark.parametrize('body,headers', [
    (b'', 'cf-mitigated: challenge\r\n'),
    (b'<script>var x=1,window._cf_chl_opt={};</script>', ''),
    (b'<script>(x=0,window["_cf_chl_opt"] = {})</script>', ''),
    (b'<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script>', ''),
    (b'<iframe src="https://www.google.com/recaptcha/api2/bframe"></iframe>', ''),
    (b'<form id="challenge-form" action="/?__cf_chl_tk=test"></form>', ''),
])
def test_c2_proven_challenge_persists(tmp_path, monkeypatch, body, headers):
    profile = Profile(tmp_path)
    reply = lambda _: (503, 'text/html', body + LOGIN, {'headers': headers})
    with reader_for(profile, monkeypatch, reply, Clock(), verified=False, limit=3) as (reader, sends):
        for _ in range(2):
            with pytest.raises(gate.ManagedNetworkStopped):
                reader.require_identity()
        assert profile.local.gate.snapshot().status_code == profile.shared.gate.snapshot().status_code == 403
        assert len(sends) == 1


def paused_job(scope, expected):
    calls = []

    def admit(job):
        calls.append('admission')
        return scope.admit_job(job)

    queue = JobService(lambda *_: calls.append('run'), dispatch_admission=admit)
    try:
        queue.enqueue('pixiv-illust', '123', 'Generated', operation_id='fixture')
        with queue._condition:
            assert queue._condition.wait_for(lambda: queue.snapshot()[0].state == 'paused', timeout=3)
        assert queue.snapshot()[0].error_code == expected
        assert calls == ['admission']
    finally:
        queue.close()


def check_message(error, code, word):
    assert job_failure_code(error) == stop_code(error) == pixiv_failure_reason(error, '') == code
    assert word in job_failure_text(code)
    assert word in pixiv_action_failure_message(SimpleNamespace(reason=code), '')


@pytest.mark.parametrize('status,body,extra', [
    (200, WIDGET, {}), (503, WIDGET, {}),
    (503, b'<input name="captcha">', {}),
    (200, b'unsupported', {'headers': 'Content-Encoding: br\r\n'}),
    (200, b'broken', {'headers': 'Content-Encoding: gzip\r\n'}),
    (200, b'<html>', {'length': HTML_LIMIT + 1}),
    (200, b'<html><main>unknown</main></html>', {}),
], ids=['widget', 'placeholder', 'input', 'br', 'gzip', 'large', 'unknown'])
def test_c3_hold_fences_all_sends_and_pins_reason(tmp_path, monkeypatch, status, body, extra):
    profile = Profile(tmp_path)
    clock = Clock()
    reply = lambda _: (status, 'text/html', body, extra)
    with reader_for(profile, monkeypatch, reply, clock, limit=3, verified=False) as (reader, sends):
        with pytest.raises(PixivReadError) as failure:
            reader.require_identity()
        assert not is_stopped(profile)
        check_message(failure.value, 'verification_pending', '保留')
        reader._verified_identity = '55'
        with ThreadPoolExecutor(2) as pool:
            for attempt in (pool.submit(get_json, reader), pool.submit(read, reader, 'display')):
                with pytest.raises(PixivReadError) as denied:
                    attempt.result(timeout=5)
                check_message(denied.value, 'verification_pending', '保留')
        with closing(PixivWriteClient(reader)) as writer, pytest.raises(PixivReadError):
            writer._csrf_token('55')
        for attempt in (owned_post, borrowed_request):
            with pytest.raises((PixivReadError, VaultError)):
                attempt(profile.shared)
        paused_job(profile.shared, 'verification_pending')
        services = SimpleNamespace(managed_network_stop=profile.shared)
        with pytest.raises(GateClosed) as batch:
            BatchRunEngine(ServicesPort(services), None)._gate()
        assert batch.value.code == 'verification_pending'
        assert ApplicationServices._metadata_network_blocked(services)
        runner = ManagedScheduleRunner(None, lambda *_: sends.append('timer'))
        assert not runner._dispatch_slot('test', claimed=False)
        assert runner.display_phase == 'blocked'
        clock.sleep(3600)
        records = reader._retry_policy.progress_snapshot()
        held, = [r for r in records if r.get('stop_cause') == 'verification_pending']
        assert is_pinned_notice(held)
        assert '認証を確認' in retry_status_text(records, acknowledged={held['notice_id']})
        assert len(sends) == 1


@pytest.mark.asyncio
async def test_c4_real_status_view_stays_pinned_until_settings_check(recovery, tmp_path, monkeypatch):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.request_status_view import RequestStatusView

    binding, _, _, _, chosen, sends, _, _ = recovery
    root = tmp_path / 'second'
    root.mkdir()
    profile = Profile(root)
    with reader_for(profile, monkeypatch, lambda _: (503, 'text/html', WIDGET, {}),
                    Clock(), verified=False) as (reader, wire):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        client = Client(ui.page('/_r2_hold'))
        view = None
        try:
            with client:
                view = RequestStatusView(binding.auth_retry_policy, compact=True)
                view.dismiss()
                await view.recheck_gate()
                assert view.root.visible and '保留' in view.label.text
                assert '認証を確認' in view.stop_reason.text
                assert not (await binding.check_authentication(chosen, _imported=True)).ok
                assert not sends
                assert (await binding.check_selected_authentication(chosen)).ok
                view.refresh()
                assert not view.root.visible
                assert sends == [URL, IDENTITY] and len(wire) == 1
        finally:
            if view:
                view.close()
            client.delete()


def test_c4_fresh_process_has_no_hold(tmp_path, monkeypatch):
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', WIDGET, {}),
                    Clock(), verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        script = """
import sys
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
owner = ManagedUserNetworkStopScope(sys.argv[1])
with owner.gate.request():
    pass
"""
        subprocess.run([sys.executable, '-B', '-c', script, str(profile.shared.root)], check=True,
                       timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        with pytest.raises(PixivReadError):
            reader.require_identity()
        assert len(sends) == 1


def test_c4_only_successful_settings_pair_opens_hold(recovery, tmp_path, monkeypatch):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    (tmp_path / 'peer').mkdir()
    profile = Profile(tmp_path / 'peer')
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', WIDGET, {}),
                    Clock(), verified=False) as (reader, wire):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        assert not binding._verify_auth_result(chosen, Event())[0].ok
        assert not binding._verify_auth_result(saved, Event())[0].ok
        assert not sends

        def confirm():
            return binding._verify_auth_result(chosen, Event(), committing=Event())[0]

        responses[IDENTITY] = HTTPStatusRejected(503)
        assert not confirm().ok
        assert sends == [URL, IDENTITY]
        assert '保留' in retry_status_text(reader._retry_policy.progress_snapshot())
        responses.clear()

        def during_pair():
            with ThreadPoolExecutor(1) as pool, pytest.raises(PixivReadError):
                pool.submit(owned_post, profile.shared).result(timeout=3)
            assert len(wire) == 1
            return OK_JSON

        responses[IDENTITY] = during_pair
        assert confirm().ok and sends == [URL, IDENTITY] * 2
        assert '保留' not in retry_status_text(reader._retry_policy.progress_snapshot())
        assert not local.gate.snapshot().blocked and not shared.gate.snapshot().blocked


def test_c3_extension_does_not_check_on_hold(tmp_path, monkeypatch):
    from pixivvault_nicegui.extension_cookie_adoption import ExtensionCookieAdoption
    from pixivvault_nicegui.extension_cookie_store import CookieCommit

    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', WIDGET, {}),
                    Clock(), verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        calls = []
        loop = SimpleNamespace(is_closed=lambda: False, call_soon_threadsafe=calls.append)
        adoption = ExtensionCookieAdoption(SimpleNamespace(closing=False), SimpleNamespace(_loop=loop, _closed=False))
        adoption.submit(CookieCommit(True, 2, 1, 10, profile.cookie, '0' * 64, None))
        assert not calls and len(sends) == 1


@pytest.mark.parametrize('value,expected', [
    ('0', 0), ('-1', None), ('invalid', None), ('15', 15), (formatdate(1020, usegmt=True), 20),
    ('9' * 14, 86400), ('9' * 5000, 86400), ('86401', 86400), (formatdate(100000, usegmt=True), 86400),
], ids=['zero', 'negative', 'invalid', 'seconds', 'date', '14-digit', 'huge', 'over', 'late'])
def test_c5_finite_hint(value, expected):
    assert retry_after_seconds({'Retry-After': value}, 1000) == expected
    assert retry_after_seconds({}, 1000) is None


@pytest.mark.parametrize('hint,wait', [
    (None, 5), ('0', 5), ('-1', 5), ('invalid', 5), ('15', 15), (formatdate(1020, usegmt=True), 20),
])
def test_c5_wire_retry_and_release(tmp_path, monkeypatch, hint, wait):
    clock, profile = Clock(), Profile(tmp_path)
    monkeypatch.setattr(gate, '_retry_clocks', lambda: (clock.wall(), clock.monotonic()))

    def reply(path):
        if len(sends) == 1:
            headers = {} if hint is None else {
                'headers': f'Date: {formatdate(1000, usegmt=True)}\r\nRetry-After: {hint}\r\n'}
            return 429, 'application/json', b'{}', headers
        return 200, 'application/json', OK_JSON, {}

    with reader_for(profile, monkeypatch, reply, clock, limit=3) as (reader, sends):
        from test_duet2_wire import READS
        assert reader._get(*READS['api'], deadline=clock.monotonic() + 60) == OK_JSON
        assert len(sends) == 2 and sends[1][0] >= sends[0][0] + wait
        assert sends[1][0] - sends[0][0] == pytest.approx(wait)
        profile.shared.require_allowed()
        assert not is_stopped(profile)


def schema(path):
    with closing(sqlite3.connect(path)) as conn:
        return (conn.execute('PRAGMA user_version').fetchone(),
                conn.execute('SELECT sql FROM sqlite_master').fetchall())


def record(profile, now, delay):
    with profile.shared.gate._exclusive():
        profile.shared.gate._record_retry_locked(delay, tuple(now))


def sidecars(profile):
    return sorted(profile.shared.root.glob('*retry*.json'))


def restart_check(profile, wall, remaining):
    script = """
import sys
from pixivvault_nicegui import managed_network_stop_gate as g
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
g._retry_clocks = lambda: (float(sys.argv[2]), 1.)
owner = ManagedUserNetworkStopScope(sys.argv[1])
try:
    owner.require_allowed()
except g.RetryAfterPending as pending:
    assert pending.remaining == float(sys.argv[3]) > 0
else:
    assert float(sys.argv[3]) == 0
"""
    subprocess.run([sys.executable, '-B', '-c', script, str(profile.shared.root), str(wall), str(remaining)],
                   check=True, timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def test_c6_wall_restart_and_single_rebase(tmp_path, monkeypatch):
    profile = Profile(tmp_path)
    now = [1000., 100.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    record(profile, now, 60)
    now[:] = [6000., 105.]
    with pytest.raises(gate.RetryAfterPending) as error:
        type(profile.shared)(profile.shared.root).require_allowed()
    assert error.value.remaining == 55
    restart_check(profile, 1059, 1)
    restart_check(profile, 1061, 0)
    record(profile, now, 60)
    restart_check(profile, 900, 60)
    path, = sidecars(profile)
    assert json.loads(path.read_text())['written_wall'] == 900
    restart_check(profile, 910, 50)
    restart_check(profile, 961, 0)


def test_c6_live_rollback_is_bounded_and_not_renewed(tmp_path, monkeypatch):
    profile = Profile(tmp_path)
    now = [100000., 1000.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    record(profile, now, 30)
    now[:] = [1000., 1002.]
    for elapsed in (0, 1, 29):
        now[:] = [1000. + elapsed, 1002. + elapsed]
        with pytest.raises(gate.RetryAfterPending) as pending:
            type(profile.shared)(profile.shared.root).require_allowed()
        assert pending.value.remaining == 30 - elapsed
        path, = sidecars(profile)
        assert json.loads(path.read_text())['written_wall'] == 1000
    now[:] = [1030., 1032.]
    profile.shared.require_allowed()


def test_c7_selected_history_wait_is_not_bad_storage_or_a_startup_lock(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_network_stop_integration import ManagedNetworkStopIntegration
    from pixivvault_nicegui.managed_network_stop_startup import attach_selected_histories, selected_history_guard
    from test_managed_network_stop_integration import _owned_root

    profile = Profile(tmp_path)
    owner = ManagedNetworkStopIntegration(_owned_root(tmp_path))
    now = [1000., 200.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    with owner.gate._exclusive():
        owner.gate._record_retry_locked(30, tuple(now))
    attach_selected_histories(profile.shared, (('images', owner.root),))
    with pytest.raises(gate.RetryAfterPending), selected_history_guard(profile.shared):
        pytest.fail('selected history ignored')
    now[:] = [1030., 230.]
    with selected_history_guard(profile.shared):
        profile.shared.require_allowed()


@pytest.mark.parametrize('damaged', [b'{', b'{"delay":NaN}', b'[]', b'x' * 65536],
                         ids=['truncated', 'nan', 'shape', 'oversized'])
def test_c5_corrupt_wait_repaired_once_and_bounded(tmp_path, monkeypatch, damaged):
    profile = Profile(tmp_path)
    now = [1000., 50.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    record(profile, now, 60)
    path, = sidecars(profile)
    path.write_bytes(damaged)
    with pytest.raises(gate.RetryAfterPending) as error:
        profile.shared.require_allowed()
    wait = error.value.remaining
    assert 0 < wait <= 86400
    repaired = json.loads(path.read_text())
    assert repaired['written_wall'] == 1000 and repaired['due_wall'] == 1000 + wait
    now[:] = [1001., 51.]
    with pytest.raises(gate.RetryAfterPending) as error:
        profile.shared.require_allowed()
    assert error.value.remaining == wait - 1
    now[:] = [1000. + wait, 50. + wait]
    profile.shared.require_allowed()
    assert not is_stopped(profile)


def test_c7_wire_compatibility_refusal_and_admission(tmp_path, monkeypatch):
    profile = Profile(tmp_path)
    before = schema(profile.shared.gate.path)
    now = [1000., 50.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    reply = lambda _: (429, 'application/json', b'{}', {'headers': 'Retry-After: 99999999999999\r\n'})
    with reader_for(profile, monkeypatch, reply, Clock(), limit=3) as (reader, sends):
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert schema(profile.shared.gate.path) == before and before[0] == (1,)
        assert not is_stopped(profile)
        with shaft_request():
            profile.shared.require_allowed()
            record(profile, now, 30)
        assert len(sidecars(profile)) == 2
        # A new reader reaches the CDN batch owner without the first policy's local latch.
        with reader_for(profile, monkeypatch, reply, Clock()) as (peer, later):
            with pytest.raises(gate.RetryAfterPending) as cdn:
                read(peer, 'display')
            check_message(cdn.value, 'retry_pending', 'Retry-After')
            text = retry_status_text(peer._retry_policy.progress_snapshot())
            assert 'Retry-After' in text and '不明' not in text and '混雑' not in text
            with pytest.raises(gate.RetryAfterPending):
                owned_post(profile.shared)
            with pytest.raises(VaultError):
                borrowed_request(profile.shared)
            assert later == []
        attempts = []

        def probe():
            attempts.append(1)
            profile.shared.require_allowed()

        with pytest.raises(gate.RetryAfterPending) as refused:
            retry_startup_lock(probe, deadline=time.monotonic() + .3)
        assert attempts == [1] and refused.value.remaining == 86400
        assert not isinstance(refused.value, gate.ManagedNetworkGateStorageError)
        check_message(refused.value, 'retry_pending', 'Retry-After')
        paused_job(profile.shared, 'retry_pending')
        with pytest.raises(gate.RetryAfterPending):
            recover_draft_auth(profile.local, profile.shared, profile.cookie, None, lambda: None, Event())
        assert len(sends) == 1
        now[:] = [87400., 86450.]
        profile.shared.require_allowed()
        assert schema(profile.shared.gate.path) == before
