"""Read diagnostics only: no connection, publisher, image, user data or external API."""
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.job_failure import JobFailure, job_failure_code, job_failure_text
from pixivvault_nicegui.job_service import JobCancelled
from pixivvault_nicegui.pixiv_read_client import (
    HTTPStatusRejected, ReadDeadlineExceeded, ResponseRejected,
)
from pixivvault_nicegui.request_policy import RequestRetryPolicy, request_checkpoint, request_scope
from pixivvault_nicegui.ui.job_views import _failure_category
from pixivvault_nicegui.ui.request_status_view import retry_status_text


def policy():
    return RequestRetryPolicy(lambda: SimpleNamespace(retry_limit=3, rate_limit_wait_seconds=3),
                              clock=lambda: 0, sleep=lambda _: pytest.fail('unexpected retry'))


def reject(p, error, deadline=10):
    def fail():
        raise error

    with pytest.raises(type(error)) as caught:
        p.execute(fail, deadline=deadline)
    assert caught.value is error


@pytest.mark.parametrize('kind,code,label', [
    (ReadDeadlineExceeded, 'read_deadline', '制限時間'),
    (ResponseRejected, 'read_response_rejected', '応答'),
])
def test_read_failure_reaches_banner_and_job_without_false_cancel(kind, code, label):
    error = kind()
    error.args = ('private diagnostic',)
    p = policy()
    reject(p, error)
    record, = p.progress_snapshot()
    text = retry_status_text([record])
    assert label in text and '中止' not in text and 'HTTP' not in text
    assert record['status'] is None and record['attempt'] == 1
    assert record['failure_code'] == code
    assert job_failure_code(error) == code
    assert job_failure_code(JobFailure(reason_code=code)) == code
    assert label in job_failure_text(code)
    assert _failure_category(SimpleNamespace(error_code=code)) == 'communication'
    assert 'private diagnostic' not in repr(record) + text + job_failure_text(code)


def test_generic_request_failure_is_not_a_user_cancellation_or_a_guessed_reason():
    class OpaqueError(RuntimeError):
        def __str__(self):
            pytest.fail('do not inspect error text')

        def __repr__(self):
            pytest.fail('do not inspect error repr')

    p = policy()
    failure = OpaqueError()
    reject(p, failure)
    text = retry_status_text(p.progress_snapshot())
    assert '失敗' in text and '中止' not in text
    assert job_failure_code(failure) == 'runner_failed'


def test_cancel_count_excludes_read_failures():
    p = policy()
    for error in (ReadDeadlineExceeded(), JobCancelled(), JobCancelled()):
        reject(p, error)
    text = retry_status_text(p.progress_snapshot())
    assert '制限時間' in text and '中止しました（2 件）' in text
    assert text.count('中止') == 1


def test_deadline_during_429_wait_is_not_another_429_or_a_manual_stop():
    p = policy()

    def rate_limited():
        raise HTTPStatusRejected(429)

    with pytest.raises(ReadDeadlineExceeded):
        p.execute(rate_limited, deadline=1)
    record, = p.progress_snapshot()
    text = retry_status_text([record])
    assert '制限時間' in text and '中止' not in text and '429' not in text
    assert record['status'] is None and not p._rate_stopped


def test_http_and_explicit_cancellation_are_not_response_validation_errors():
    p = policy()
    reject(p, JobCancelled())
    assert '中止しました' in retry_status_text(p.progress_snapshot())
    for status in (403, 404, 429):
        assert job_failure_code(HTTPStatusRejected(status)) == 'runner_failed'
    p = policy()
    reject(p, HTTPStatusRejected(403))
    record, = p.progress_snapshot()
    assert (record['phase'], record['status']) == ('failed', 403)
    assert 'HTTP 403' in retry_status_text([record])


def test_handled_checkpoint_does_not_relabel_a_later_failed_read():
    p = policy()
    stopping = False

    def guard():
        if stopping:
            raise RuntimeError()

    def operation():
        nonlocal stopping
        stopping = True
        try:
            request_checkpoint()
        except RuntimeError:
            pass
        raise RuntimeError()

    with request_scope(checkpoint=guard), pytest.raises(RuntimeError):
        p.execute(operation, deadline=10)
    assert '失敗' in retry_status_text(p.progress_snapshot())


def test_control_exit_is_scoped_to_the_callback_that_signalled_it():
    p = policy()
    stopping = False

    def guard():
        if stopping:
            raise RuntimeError()

    def operation():
        nonlocal stopping
        stopping = True
        request_checkpoint()

    with request_scope(checkpoint=guard), pytest.raises(RuntimeError):
        p.execute(operation, deadline=10)
    control, = p.progress_snapshot()
    assert '中止しました' in retry_status_text([control])
    reject(p, RuntimeError())
    assert '失敗' in retry_status_text(p.progress_snapshot())


@pytest.mark.parametrize('error,code', [
    (ReadDeadlineExceeded, 'read_deadline'),
    (ResponseRejected, 'read_response_rejected'),
])
def test_typed_failure_survives_managed_worker_boundary(error, code):
    # Existing helper fails at resolution, before an image, file or network read.
    from test_q01_failure_reasons import run_failure
    snapshot = run_failure(error, managed=True)
    assert (snapshot.state, snapshot.error_code, snapshot.result) == ('error', code, None)
