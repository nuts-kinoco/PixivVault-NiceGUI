from pixivvault_nicegui.job_failure import job_failure_code, job_failure_text
from pixivvault_nicegui.pixiv_read_client import ResponseLimitExceeded


def test_oversize_response_has_public_reason():
    code = job_failure_code(ResponseLimitExceeded())
    assert code == 'response_too_large'
    assert '256MiB' in job_failure_text(code)
