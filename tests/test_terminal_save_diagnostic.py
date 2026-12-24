"""Terminal save diagnostics only; no actual or placeholder media/transport."""
import logging

import pytest

from pixivvault_nicegui import managed_downloads as downloads
from pixivvault_nicegui.account_scope import AccountMismatch
from pixivvault_nicegui.job_service import JobCancelled, JobRequestPaused
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain
from pixivvault_nicegui.managed_network_stop_transport import StaleCredentialReader
from pixivvault_nicegui.native_get_drain import NativeGetDrainInProgress
from pixivvault_nicegui.preferences import PreferencesError
from pixivvault_nicegui.pixiv_read_client import (
    CookieSourceRejected, HTTPStatusRejected, ReadDeadlineExceeded, ResponseRejected, TransportFailed,
    _InterruptedRead, _PooledConnectionLost,
)
from test_q01_failure_reasons import run_failure


def diagnostic(caplog):
    record, = [r for r in caplog.records if r.name == downloads.__name__]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None and record.exc_text is None and record.stack_info is None
    assert 'sensitive' not in repr(record.args)
    return record.getMessage()


@pytest.mark.parametrize('error,reason,fields', [
    (ReadDeadlineExceeded(), 'read_deadline', 'type=ReadDeadlineExceeded'),
    (HTTPStatusRejected(404), 'http_not_found', 'type=HTTPStatusRejected status=404'),
    (downloads.ManagedDownloadError('sensitive', reason_code='image_format_invalid'),
     'image_format_invalid', 'type=ManagedDownloadError'),
])
def test_diagnostic_precedes_sanitization_but_does_not_change_job(error, reason, fields, caplog):
    error.args = ('sensitive',)
    result = run_failure(lambda: error, managed=True)
    assert (result.state, result.error_code, result.result) == ('error', reason, None)
    assert diagnostic(caplog) == 'managed save failure stage=record_lookup ' + fields


def test_real_cancel_is_not_a_save_failure(caplog):
    result = run_failure(JobCancelled, managed=True)
    assert result.state == 'stopped'
    assert not any(r.name == downloads.__name__ for r in caplog.records)


@pytest.mark.parametrize('stage,error,fields', [
    ('IDENTITY', CookieSourceRejected(), 'type=CookieSourceRejected'),
    ('IDENTITY', AccountMismatch(), 'type=AccountMismatch'),
    ('IDENTITY', StaleCredentialReader('sensitive'), 'type=StaleCredentialReader'),
    ('IDENTITY', SharedGetOutcomeUncertain(), 'type=SharedGetOutcomeUncertain'),
    ('IDENTITY', NativeGetDrainInProgress(), 'type=NativeGetDrainInProgress'),
    ('IDENTITY', PreferencesError('sensitive'), 'type=PreferencesError'),
    ('PAGE_LOOKUP', HTTPStatusRejected(403), 'type=HTTPStatusRejected status=403'),
    ('ORIGINAL_REQUEST', HTTPStatusRejected(429), 'type=HTTPStatusRejected status=429'),
    ('ORIGINAL_REQUEST', TransportFailed(), 'type=TransportFailed'),
    ('ORIGINAL_REQUEST', _InterruptedRead(), 'type=_InterruptedRead'),
    ('ORIGINAL_REQUEST', _PooledConnectionLost(), 'type=_PooledConnectionLost'),
    ('ORIGINAL_REQUEST', ResponseRejected(), 'type=ResponseRejected'),
    ('RESPONSE_VALIDATION', downloads.ManagedDownloadError('sensitive'), 'type=ManagedDownloadError'),
    ('FIRST_WRITE', PermissionError('sensitive'), 'type=PermissionError'),
    ('PAGE_WRITE', OSError('sensitive'), 'type=OSError'),
])
def test_allowlisted_stage_and_exception_only(stage, error, fields, caplog):
    if type(error) is not HTTPStatusRejected:
        error.status_code = 412  # Never infer HTTP from an unrelated field.
    downloads._warn_save_failure(downloads._SaveStage[stage], error)
    assert diagnostic(caplog) == f'managed save failure stage={stage.lower()} {fields}'


def test_type_labels_are_fixed_even_if_a_class_name_is_rewritten(caplog):
    original = ReadDeadlineExceeded.__name__
    try:
        ReadDeadlineExceeded.__name__ = 'sensitive'
        downloads._warn_save_failure(downloads._SaveStage.ORIGINAL_REQUEST, ReadDeadlineExceeded())
    finally:
        ReadDeadlineExceeded.__name__ = original
    assert diagnostic(caplog) == 'managed save failure stage=original_request type=ReadDeadlineExceeded'


def test_existing_gate_stop_keeps_distinct_type_and_reason(caplog):
    # Exercise the carrier only; do not invoke a gate or record an actual refusal.
    stop = ManagedNetworkStopped.__new__(ManagedNetworkStopped)
    stop.status_code = 403
    result = run_failure(lambda: stop, managed=True)
    assert (result.state, result.error_code, result.result) == ('error', 'network_stopped', None)
    assert diagnostic(caplog) == 'managed save failure stage=record_lookup type=ManagedNetworkStopped status=403'


def test_untrusted_subtype_cannot_supply_name_status_or_text(caplog):
    class Sensitive(HTTPStatusRejected):
        @property
        def status_code(self):
            pytest.fail('foreign status property read')

        def __repr__(self):
            pytest.fail('repr read')

        def __str__(self):
            pytest.fail('message read')

    error = Sensitive.__new__(Sensitive)
    error.__cause__ = HTTPStatusRejected(503)
    downloads._warn_save_failure(downloads._SaveStage.ORIGINAL_REQUEST, error)
    assert diagnostic(caplog) == 'managed save failure stage=original_request type=Unknown'


@pytest.mark.parametrize('code', [True, 99, 600, 'sensitive'])
def test_corrupt_status_never_output(code, caplog):
    error = HTTPStatusRejected(404)
    error.status_code = code
    downloads._warn_save_failure(downloads._SaveStage.ORIGINAL_REQUEST, error)
    assert diagnostic(caplog) == 'managed save failure stage=original_request type=HTTPStatusRejected'


def test_non_stage_and_control_signals_are_not_diagnostics(caplog):
    downloads._warn_save_failure('sensitive', RuntimeError('sensitive'))
    for error in (JobCancelled(), JobRequestPaused()):
        downloads._warn_save_failure(downloads._SaveStage.ORIGINAL_REQUEST, error)
    assert not any(r.name == downloads.__name__ for r in caplog.records)


def test_broken_log_handler_cannot_replace_rate_stop(monkeypatch):
    error = HTTPStatusRejected(429)
    error.process_rate_stopped = True
    seen = []

    def broken(*args, **kwargs):
        seen.append(True)
        raise RuntimeError('sensitive')

    monkeypatch.setattr(logging.getLogger(downloads.__name__), 'warning', broken)
    result = run_failure(lambda: error, managed=True)
    assert seen == [True]
    assert (result.state, result.error_code, result.result) == ('error', 'process_rate_stopped', None)
